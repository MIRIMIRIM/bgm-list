// Fetches the latest Bangumi Archive dump (and optionally Syoboi Calendar db.php),
// matches anime_list rows in [time1, time2), cross-checks episode counts,
// and presents a Markdown review report without writing to PostgreSQL.
export const meta = {
  name: "bgm-sync-proposal",
  title: "Bangumi + Syoboi 同步匹配提案",
  description: "从 Bangumi Archive 拉取最新 subject.jsonlines（自动缓存），可选联动 Syoboi Calendar (db.php) 交叉验证集数与放送档期，匹配指定时间区间内的 anime_list 条目并生成提案 TSV 与复核报告（不自动写库）。",
  whenToUse: "每季度准备补全中文名、集数、开播日期、官网、官 X、档期与外部 ID 前，先生成待确认的匹配提案。",
  params: {
    time1: {
      type: "string",
      description: "起始日期（含，YYYY-MM-DD），例如 2026-12-01。",
      required: true,
    },
    time2: {
      type: "string",
      description: "结束日期（不含，YYYY-MM-DD），例如 2027-04-01。",
      required: true,
    },
    refresh: {
      type: "boolean",
      description: "是否强制重新下载最新 Bangumi Archive 压缩包。",
      default: false,
    },
    include_syoboi: {
      type: "boolean",
      description: "是否同时调用 cal.syoboi.jp/db.php（含 ProgLookup 30h 首播时间）交叉验证集数并提取档期/半年/一举线索。",
      default: true,
    },
    include_tba: {
      type: "boolean",
      description: "是否顺带扫描 TBA（2099-12-31 / YYYY-12-31）条目，检测已定档转正项。",
      default: true,
    },
    dump: {
      type: "string",
      description: "可选：本地已有 dump 目录或 subject.jsonlines 路径；留空则自动拉取最新 Archive。",
      default: "",
    },
    out: {
      type: "string",
      description: "Bangumi 提案 TSV 输出路径。",
      default: "work/bgm_proposal.tsv",
    },
    syoboi_out: {
      type: "string",
      description: "Syoboi 提案 TSV 输出路径。",
      default: "work/syoboi_proposal.tsv",
    },
  },
  steps: [
    { id: "fetch", title: "拉取 Bangumi Archive" },
    { id: "match", title: "匹配 Bangumi 生成提案", after: ["fetch"] },
    { id: "syoboi", title: "联动 Syoboi 交叉核对集数与档期", after: ["match"] },
    { id: "report", title: "汇总双源复核清单", after: ["syoboi"] },
  ],
};

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const time1 = String(args.time1 ?? "").trim();
const time2 = String(args.time2 ?? "").trim();
if (!DATE_RE.test(time1) || !DATE_RE.test(time2)) {
  throw new Error(`time1 和 time2 必须是 YYYY-MM-DD 格式，收到: time1=${time1}, time2=${time2}`);
}

const refresh = Boolean(args.refresh ?? meta.params.refresh.default);
const includeSyoboi = Boolean(args.include_syoboi ?? meta.params.include_syoboi.default);
const includeTba = Boolean(args.include_tba ?? meta.params.include_tba.default);
const dumpArg = String(args.dump ?? meta.params.dump.default).trim();
const outPath = String(args.out ?? meta.params.out.default).trim() || "work/bgm_proposal.tsv";
const syoboiOutPath = String(args.syoboi_out ?? meta.params.syoboi_out.default).trim() || "work/syoboi_proposal.tsv";

function psQuote(value) {
  return `'${String(value).replace(/'/g, "''")}'`;
}

function commandText(res) {
  if (typeof res === "string") return res;
  if (!res || typeof res !== "object") return "";
  return [res.stdout, res.output, res.stderr].filter(Boolean).join("\n");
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

const subjectPath = await step("fetch", async () => {
  if (dumpArg) {
    present(`使用指定离线数据：\`${dumpArg}\``);
    return dumpArg;
  }
  const cmd = refresh ? "python scripts/bgm_archive.py --refresh" : "python scripts/bgm_archive.py";
  const res = await tools.shell_command({ command: cmd });
  const text = commandText(res);
  if (commandExitCode(res) !== 0) {
    throw new Error(`拉取 Bangumi Archive 失败:\n${text}`);
  }
  const m = text.match(/Ready:\s*(.+)/);
  const resolved = m ? m[1].trim() : "";
  present(`Bangumi Archive 已就绪：\`${resolved || ".cache/bgm-archive"}\``);
  return resolved;
});

const matchOutput = await step("match", async () => {
  const parts = [
    "python",
    "scripts/bgm_match.py",
    psQuote(time1),
    psQuote(time2),
    "--out",
    psQuote(outPath),
  ];
  if (includeTba) {
    parts.push("--include-tba");
  }
  if (subjectPath) {
    parts.push("--dump", psQuote(subjectPath));
  }
  const res = await tools.shell_command({ command: parts.join(" ") });
  const text = commandText(res);
  if (commandExitCode(res) !== 0) {
    throw new Error(`匹配脚本执行失败:\n${text}`);
  }
  return text.trim();
});

const syoboiOutput = await step("syoboi", async () => {
  if (!includeSyoboi) {
    present("已跳过 Syoboi 交叉核对（`include_syoboi=false`）。");
    return "";
  }
  const parts = [
    "python",
    "scripts/syoboi_sync.py",
    "--time1",
    psQuote(time1),
    "--time2",
    psQuote(time2),
    "--out",
    psQuote(syoboiOutPath),
  ];
  if (includeTba) {
    parts.push("--include-tba");
  }
  const res = await tools.shell_command({ command: parts.join(" ") });
  const text = commandText(res);
  if (commandExitCode(res) !== 0) {
    throw new Error(`Syoboi 同步脚本执行失败:\n${text}`);
  }
  present(`Syoboi 交叉核对完成：\`${syoboiOutPath}\``);
  return text.trim();
});

return step("report", async () => {
  const fileRes = await tools.read_file({ path: outPath });
  const rows = parseTsv(fileRes.content ?? fileRes);

  const syoboiByTitle = new Map();
  if (includeSyoboi) {
    const syRes = await tools.read_file({ path: syoboiOutPath });
    for (const sr of parseTsv(syRes.content ?? syRes)) {
      syoboiByTitle.set(sr.db_title, sr);
    }
  }

  const count = (pred) => rows.filter(pred).length;
  const noMatch = rows.filter((r) => r.match === "NONE");
  const dateChanges = rows.filter((r) => r.new_time_begin_date);
  const nonExact = rows.filter((r) => r.match !== "exact" && r.match !== "stored-id" && r.match !== "NONE");
  const needReview = rows.filter((r) => r.note);

  const epConflicts = [];
  const syoboiTimes = [];
  let epBothAgree = 0;
  let syoboiSlots = 0;
  let syoboiTids = 0;
  for (const r of rows) {
    const sr = syoboiByTitle.get(r.db_title);
    if (!sr) continue;
    if (sr.new_syoboi_tid) syoboiTids += 1;
    if (sr.slot_hint) syoboiSlots += 1;
    if (sr.new_time_begin) {
      syoboiTimes.push({
        db_title: r.db_title,
        old_tb: r.old_time_begin,
        new_tb: sr.new_time_begin,
        ch: sr.prog_first_ch || sr.syoboi_first_ch || "",
      });
    }
    const bgmEp = r.new_episode ? Number(r.new_episode) : null;
    const syEp = sr.new_episode ? Number(sr.new_episode) : null;
    if (bgmEp && syEp) {
      if (bgmEp === syEp) {
        epBothAgree += 1;
      } else {
        epConflicts.push({
          db_title: r.db_title,
          bgm_ep: bgmEp,
          syoboi_ep: syEp,
          span: sr.syoboi_span || "",
          first_ch: sr.syoboi_first_ch || "",
        });
      }
    }
  }

  const summary = {
    range: [time1, time2],
    outPath,
    syoboiOutPath: includeSyoboi ? syoboiOutPath : "",
    total: rows.length,
    new_bgm_id: count((r) => Boolean(r.new_bgm_id)),
    new_title_chi: count((r) => Boolean(r.new_title_chi)),
    new_episode: count((r) => Boolean(r.new_episode)),
    ep_both_agree: epBothAgree,
    ep_conflicts: epConflicts.length,
    new_time_begin_date: dateChanges.length,
    new_official_site: count((r) => Boolean(r.new_official_site)),
    new_official_twi: count((r) => Boolean(r.new_official_twi)),
    new_syoboi_tid: syoboiTids,
    syoboi_prog_times: syoboiTimes.length,
    syoboi_slots: syoboiSlots,
    non_exact: nonExact.length,
    no_match: noMatch.length,
    need_review: needReview.length,
  };

  const md = [
    `## Bangumi + Syoboi 匹配提案（\`${time1}\` ～ \`${time2}\`）`,
    "",
    `- Bangumi 提案：[${outPath}](${outPath})${includeSyoboi ? ` · Syoboi 提案：[${syoboiOutPath}](${syoboiOutPath})` : ""}`,
    `- 总条目：**${summary.total}** · 补 \`bgm_id\` **+${summary.new_bgm_id}** · 补中文名 **+${summary.new_title_chi}** · 补集数 **+${summary.new_episode}**（双源一致 **${summary.ep_both_agree}** / 冲突 **${summary.ep_conflicts}**）· 补日期 **+${summary.new_time_begin_date}** · 补官网 **+${summary.new_official_site}** · 补官 X **+${summary.new_official_twi}**`,
    `- Syoboi 补充：\`syoboi_tid\` **+${summary.new_syoboi_tid}** · ProgLookup 30h 首播时间 **+${summary.syoboi_prog_times}** · TV 档期线索 **${summary.syoboi_slots}** · 未匹配：**${summary.no_match}** · 非精确匹配：**${summary.non_exact}** · 有备注需复核：**${summary.need_review}**`,
  ];

  if (syoboiTimes.length > 0) {
    md.push("", "### Syoboi ProgLookup 拟补全精确首播时间（30h JST）", "", "| 作品 | 原时间 | 提案 30h 时间 | 最速台 |", "| --- | --- | --- | --- |");
    for (const t of syoboiTimes) {
      md.push(`| ${escapeCell(t.db_title)} | \`${escapeCell(t.old_tb)}\` | \`${escapeCell(t.new_tb)}\` | ${escapeCell(t.ch)} |`);
    }
  }

  if (epConflicts.length > 0) {
    md.push("", "### 集数双源冲突（Bangumi ≠ Syoboi，请人工确认）", "", "| 作品 | Bangumi 集数 | Syoboi 集数 | 放送跨度 | 最速台 |", "| --- | ---: | ---: | --- | --- |");
    for (const c of epConflicts) {
      md.push(`| ${escapeCell(c.db_title)} | ${c.bgm_ep} | ${c.syoboi_ep} | ${escapeCell(c.span)} | ${escapeCell(c.first_ch)} |`);
    }
  }

  if (noMatch.length > 0) {
    md.push("", "### 未匹配条目", "", "| 原标题 | 原时间 | 类型 |", "| --- | --- | --- |");
    for (const r of noMatch) {
      md.push(`| ${escapeCell(r.db_title)} | \`${escapeCell(r.old_time_begin)}\` | ${escapeCell(r.atype)} |`);
    }
  }

  if (dateChanges.length > 0) {
    md.push("", "### 拟变更日期", "", "| 作品 | 原时间 | 提案日期 | Bangumi 条目 |", "| --- | --- | --- | --- |");
    for (const r of dateChanges) {
      md.push(`| ${escapeCell(r.db_title)} | \`${escapeCell(r.old_time_begin)}\` | \`${escapeCell(r.new_time_begin_date)}\` | #${escapeCell(r.bgm_id)} ${escapeCell(r.bgm_name)} |`);
    }
  }

  if (nonExact.length > 0) {
    md.push("", "### 非精确匹配（请复核）", "", "| 匹配方式 | 作品 | Bangumi 条目 | 提案中文名 |", "| --- | --- | --- | --- |");
    for (const r of nonExact) {
      md.push(`| \`${escapeCell(r.match)}\` | ${escapeCell(r.db_title)} | #${escapeCell(r.bgm_id)} ${escapeCell(r.bgm_name)} | ${escapeCell(r.new_title_chi || "—")} |`);
    }
  }

  if (needReview.length > 0) {
    md.push("", "### 复核备注", "");
    for (const r of needReview) {
      md.push(`- \`[${escapeCell(r.match)}]\` ${escapeCell(r.db_title)}：${escapeCell(r.note)}`);
    }
  }

  md.push(
    "",
    "> 确认后整理为 `work/update_plan.tsv`，先运行 `python scripts/apply_plan.py --plan work/update_plan.tsv` 预览，确认无误再执行 `--run` 并运行 `pg-export-site` workflow（或 `python scripts/export_schedule.py` + `site/` 下 `lunet build`）。"
  );

  present(md.join("\n"));
  return { summary, matchOutput, syoboiOutput };
});
