// Runs Stage 3 collect_weekly_proposals.py (read-only against PostgreSQL),
// runs a dry-run preview via apply_plan.py when actionable rows exist,
// and presents red conflicts, actionable updates/inserts, and next-step commands.
export const meta = {
  name: "weekly-anime-proposals",
  title: "每周四路提案合流与复核",
  description: "只读拉取 feed_manager.anime_proposals (pending)，联合 Bangumi Archive、Syoboi ProgLookup、discover_new 与外部核查发现生成周更复核单，并对可执行更新/新增自动跑一次 apply_plan dry-run 预演。",
  whenToUse: "每周定期汇总新番/续作定档与元数据变更提案、检查多源红灯冲突，并在落库前做一次干跑验证。",
  params: {
    seasons: {
      type: "string",
      description: "空格或逗号分隔的目标季度（如 \"2027-01 2027-04\"）；留空则自动选取当前季度与下一季度。",
      default: "",
    },
    min_confidence: {
      type: "string",
      description: "进入可执行更新计划的最低置信度：high（默认）、medium 或 low。",
      default: "high",
    },
    skip_bangumi: {
      type: "boolean",
      description: "是否跳过 Bangumi Archive 匹配。",
      default: false,
    },
    skip_syoboi: {
      type: "boolean",
      description: "是否跳过 Syoboi Calendar 同步与交叉核对。",
      default: false,
    },
    offline_syoboi: {
      type: "boolean",
      description: "仅使用 .cache/syoboi 本地缓存，不联网请求 cal.syoboi.jp。",
      default: false,
    },
    no_prog_lookup: {
      type: "boolean",
      description: "联网同步 Syoboi 时是否跳过逐作 ProgLookup 首播时间查询。",
      default: false,
    },
    dump: {
      type: "string",
      description: "可选：本地 Bangumi dump 目录或 subject.jsonlines 路径；留空则自动检查并复用/拉取最新 Archive。",
      default: "",
    },
    external: {
      type: "string",
      description: "可选：外部核查 JSON 路径（空格或逗号分隔；留空时若存在 work/external_findings.json 会自动读取）。",
      default: "",
    },
    run_dry_run: {
      type: "boolean",
      description: "生成计划后是否自动运行一次只读 apply_plan.py dry-run 预演。",
      default: true,
    },
    update_plan_out: {
      type: "string",
      description: "可执行更新计划 TSV 输出路径。",
      default: "work/weekly_update_plan.tsv",
    },
    insert_plan_out: {
      type: "string",
      description: "候选新增计划 TSV 输出路径。",
      default: "work/weekly_insert_plan.tsv",
    },
    review_out: {
      type: "string",
      description: "人工复核清单 TSV 输出路径。",
      default: "work/weekly_review.tsv",
    },
    report_out: {
      type: "string",
      description: "Markdown 复核报告输出路径。",
      default: "work/weekly_review_report.md",
    },
  },
  steps: [
    { id: "collect", title: "四路提案合流（只读）" },
    { id: "preview", title: "Apply 干跑预演", after: ["collect"] },
    { id: "report", title: "汇总冲突、可执行项与落库命令", after: ["preview"] },
  ],
};

const SEASON_RE = /^\d{4}-(01|04|07|10)$/;
const VALID_CONFIDENCES = new Set(["high", "medium", "low"]);

function splitList(raw) {
  return String(raw ?? "")
    .split(/[\s,;]+/)
    .map((x) => x.trim())
    .filter(Boolean);
}

const seasonsList = splitList(args.seasons ?? meta.params.seasons.default);
for (const s of seasonsList) {
  if (!SEASON_RE.test(s)) {
    throw new Error(`seasons 参数格式无效（需为 YYYY-01/04/07/10），收到: ${s}`);
  }
}

const minConfidence = String(args.min_confidence ?? meta.params.min_confidence.default).trim().toLowerCase();
if (!VALID_CONFIDENCES.has(minConfidence)) {
  throw new Error(`min_confidence 必须为 high/medium/low，收到: ${minConfidence}`);
}

const skipBangumi = Boolean(args.skip_bangumi ?? meta.params.skip_bangumi.default);
const skipSyoboi = Boolean(args.skip_syoboi ?? meta.params.skip_syoboi.default);
const offlineSyoboi = Boolean(args.offline_syoboi ?? meta.params.offline_syoboi.default);
const noProgLookup = Boolean(args.no_prog_lookup ?? meta.params.no_prog_lookup.default);
const dumpArg = String(args.dump ?? meta.params.dump.default).trim();
const externalList = splitList(args.external ?? meta.params.external.default);
const runDryRun = Boolean(args.run_dry_run ?? meta.params.run_dry_run.default);
const updatePlanOut = String(args.update_plan_out ?? meta.params.update_plan_out.default).trim() || "work/weekly_update_plan.tsv";
const insertPlanOut = String(args.insert_plan_out ?? meta.params.insert_plan_out.default).trim() || "work/weekly_insert_plan.tsv";
const reviewOut = String(args.review_out ?? meta.params.review_out.default).trim() || "work/weekly_review.tsv";
const reportOut = String(args.report_out ?? meta.params.report_out.default).trim() || "work/weekly_review_report.md";

function psQuote(value) {
  return `'${String(value).replace(/'/g, "''")}'`;
}

function commandText(res) {
  if (typeof res === "string") return res;
  if (!res || typeof res !== "object") return "";
  return [res.stdout, res.output, res.stderr].filter(Boolean).join("\n").trim();
}

function commandExitCode(res) {
  if (!res || typeof res !== "object") return 0;
  return res.exitCode ?? res.exit_code ?? 0;
}

function parseTsv(raw) {
  const text = String(raw || "").replace(/^\uFEFF/, "");
  const lines = text.split(/\r?\n/).filter((line) => line.length > 0);
  if (lines.length === 0) return [];
  const headers = lines[0].split("\t");
  return lines.slice(1).map((line) => {
    const cols = line.split("\t");
    const row = {};
    for (let i = 0; i < headers.length; i += 1) {
      row[headers[i]] = cols[i] ?? "";
    }
    return row;
  });
}

function escapeCell(value) {
  return String(value ?? "").replace(/\|/g, "\\|").replace(/\r?\n/g, " ").trim();
}

function summarizeUpdateOps(row) {
  const ops = [];
  for (const [k, v] of Object.entries(row)) {
    if (!v) continue;
    if (k.startsWith("new_")) {
      ops.push(`${k.slice(4)}=${v}`);
    } else if (k.startsWith("replace_")) {
      ops.push(`${k}=${v}`);
    }
  }
  return ops.join("; ");
}

const collectOut = await step("collect", async () => {
  const parts = [
    "python",
    "scripts/collect_weekly_proposals.py",
    "--min-confidence",
    psQuote(minConfidence),
    "--update-plan-out",
    psQuote(updatePlanOut),
    "--insert-plan-out",
    psQuote(insertPlanOut),
    "--review-out",
    psQuote(reviewOut),
    "--report-out",
    psQuote(reportOut),
  ];

  if (seasonsList.length > 0) {
    parts.push("--seasons", ...seasonsList.map(psQuote));
  }
  if (skipBangumi) parts.push("--skip-bangumi");
  if (skipSyoboi) parts.push("--skip-syoboi");
  if (offlineSyoboi) parts.push("--offline-syoboi");
  if (noProgLookup) parts.push("--no-prog-lookup");
  if (dumpArg) parts.push("--dump", psQuote(dumpArg));
  if (externalList.length > 0) {
    parts.push("--external", ...externalList.map(psQuote));
  }

  const res = await tools.shell_command({ command: parts.join(" ") });
  const text = commandText(res);
  if (commandExitCode(res) !== 0) {
    throw new Error(`collect_weekly_proposals.py 执行失败:\n${text}`);
  }

  present(["### 四路合流执行输出", "```text", text, "```"].join("\n"));
  return text;
});

const previewData = await step("preview", async () => {
  const [updRes, insRes] = await Promise.all([
    tools.read_file({ path: updatePlanOut }),
    tools.read_file({ path: insertPlanOut }),
  ]);
  const updateRows = parseTsv(updRes.content ?? updRes);
  const insertRows = parseTsv(insRes.content ?? insRes);

  if (!runDryRun) {
    present("已按参数跳过 dry-run 预演（`run_dry_run=false`）。");
    return { skipped: true, dryRunOut: "", updateCount: updateRows.length, insertCount: insertRows.length };
  }

  if (updateRows.length === 0 && insertRows.length === 0) {
    present("可执行更新与候选新增均为 0 行，无需运行 `apply_plan.py` dry-run。");
    return { skipped: false, dryRunOut: "", updateCount: 0, insertCount: 0 };
  }

  const parts = ["python", "scripts/apply_plan.py", "--max-preview", "40"];
  if (updateRows.length > 0) {
    parts.push("--plan", psQuote(updatePlanOut));
  }
  if (insertRows.length > 0) {
    parts.push("--insert-plan", psQuote(insertPlanOut));
  }

  const res = await tools.shell_command({ command: parts.join(" ") });
  const dryRunOut = commandText(res);
  if (commandExitCode(res) !== 0) {
    throw new Error(`apply_plan.py dry-run 预演失败:\n${dryRunOut}`);
  }

  present(["### Apply Dry-run 预演", "```text", dryRunOut, "```"].join("\n"));
  return { skipped: false, dryRunOut, updateCount: updateRows.length, insertCount: insertRows.length };
});

return step("report", async () => {
  const [updRes, insRes, revRes, repRes] = await Promise.all([
    tools.read_file({ path: updatePlanOut }),
    tools.read_file({ path: insertPlanOut }),
    tools.read_file({ path: reviewOut }),
    tools.read_file({ path: reportOut }),
  ]);

  const updateRows = parseTsv(updRes.content ?? updRes);
  const insertRows = parseTsv(insRes.content ?? insRes);
  const reviewRows = parseTsv(revRes.content ?? revRes);
  const reportMd = String(repRes.content ?? repRes ?? "");

  const redConflicts = reviewRows.filter((r) => r.severity === "RED_CONFLICT");
  const reviewOnly = reviewRows.filter((r) => r.severity !== "RED_CONFLICT");

  const md = [
    `## 每周提案合流结果（置信度门槛：\`${minConfidence}\`）`,
    "",
    `- **可执行更新**：**${updateRows.length}** 行（[${updatePlanOut}](${updatePlanOut})）`,
    `- **候选新增**：**${insertRows.length}** 条（[${insertPlanOut}](${insertPlanOut})）`,
    `- **红灯冲突（` + "`RED_CONFLICT`" + `）**：**${redConflicts.length}** 项 · **待复核（` + "`REVIEW`" + `）**：**${reviewOnly.length}** 项（[${reviewOut}](${reviewOut})）`,
    `- **完整报告**：[${reportOut}](${reportOut})`,
  ];

  if (redConflicts.length > 0) {
    md.push("", "### 🔴 冲突标红（已自动拦截，待人工裁决）", "", "| 类型 | 作品 | 字段 | DB 现值 | 竞合值 / 说明 | 来源 | Proposal IDs |", "| --- | --- | --- | --- | --- | --- | --- |");
    for (const r of redConflicts.slice(0, 30)) {
      md.push(`| ${escapeCell(r.kind)} | ${escapeCell(r.db_title)} | \`${escapeCell(r.field)}\` | \`${escapeCell(r.db_value || "—")}\` | ${escapeCell(r.competing_values || r.proposed_value || r.reason)} | ${escapeCell(r.sources)} | \`${escapeCell(r.proposal_ids || "—")}\` |`);
    }
    if (redConflicts.length > 30) {
      md.push("", `> 另有 ${redConflicts.length - 30} 项红灯冲突详见 [${reviewOut}](${reviewOut})。`);
    }
  }

  if (updateRows.length > 0) {
    md.push("", "### ✅ 拟写入更新清单预览", "", "| 作品 | 原 `time_begin` | 拟变更字段 | Proposal IDs |", "| --- | --- | --- | --- |");
    for (const r of updateRows.slice(0, 25)) {
      md.push(`| ${escapeCell(r.db_title)} | \`${escapeCell(r.old_time_begin || "—")}\` | ${escapeCell(summarizeUpdateOps(r) || "仅状态归档")} | \`${escapeCell(r.proposal_ids || "—")}\` |`);
    }
    if (updateRows.length > 25) {
      md.push("", `> 另有 ${updateRows.length - 25} 行更新详见 [${updatePlanOut}](${updatePlanOut})。`);
    }
  }

  if (insertRows.length > 0) {
    md.push("", "### 🆕 候选新增清单预览", "", "| 标题 | 类型 | `time_begin` | 来源 | 疑重提示 | Proposal IDs |", "| --- | --- | --- | --- | --- | --- |");
    for (const r of insertRows.slice(0, 20)) {
      md.push(`| ${escapeCell(r.title)} | ${escapeCell(r.atype || "TVA")} | \`${escapeCell(r.time_begin || "2099-12-31")}\` | ${escapeCell(r.sources)} | ${escapeCell(r.possible_dup || "—")} | \`${escapeCell(r.proposal_ids || "—")}\` |`);
    }
    if (insertRows.length > 20) {
      md.push("", `> 另有 ${insertRows.length - 20} 条候选新增详见 [${insertPlanOut}](${insertPlanOut})。`);
    }
  }

  md.push("", "### 🟢 确认无误后执行命令", "", "```powershell");
  if (updateRows.length > 0 && insertRows.length > 0) {
    md.push(`python scripts/apply_plan.py --plan ${updatePlanOut} --insert-plan ${insertPlanOut} --run --confirm-insert`);
  } else if (updateRows.length > 0) {
    md.push(`python scripts/apply_plan.py --plan ${updatePlanOut} --run`);
  } else if (insertRows.length > 0) {
    md.push(`python scripts/apply_plan.py --insert-plan ${insertPlanOut} --run --confirm-insert`);
  } else {
    md.push("# 本轮暂无直接可执行的新增或更新；如有待驳回提案可执行：");
    md.push("python scripts/apply_plan.py --run --reject-proposals <uuid1> <uuid2>");
  }
  md.push("```");
  md.push("", "> 落库时 `apply_plan.py --run` 会自动回写 `feed_manager.anime_proposals` 状态并刷新 `site/watchlist.json`；需要全站构建与测试时，可接着运行 `pg-export-site` workflow。");

  present(md.join("\n"));

  return {
    summary: {
      seasons: seasonsList.length > 0 ? seasonsList : "default",
      minConfidence,
      updatePlanCount: updateRows.length,
      insertPlanCount: insertRows.length,
      redConflictCount: redConflicts.length,
      reviewCount: reviewOnly.length,
      dryRunExecuted: runDryRun && !previewData.skipped && (updateRows.length > 0 || insertRows.length > 0),
    },
    outputs: {
      updatePlanOut,
      insertPlanOut,
      reviewOut,
      reportOut,
    },
    redConflicts: redConflicts.slice(0, 50),
    collectOut,
    dryRunOut: previewData.dryRunOut,
    reportExcerpt: reportMd.slice(0, 2000),
  };
});
