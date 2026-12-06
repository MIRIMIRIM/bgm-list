// Exports anime_list from PostgreSQL into Lunet data & search index,
// verifies the Lunet build and unit tests, and reports git status without auto-committing.
export const meta = {
  name: "pg-export-site",
  title: "从 PostgreSQL 导出并构建站点",
  description: "只读读取 PostgreSQL anime_list 表，刷新全库季度/剧场版/未定档数据与全站搜索索引，执行 Lunet 构建与单测校验，并汇总待提交变更。",
  whenToUse: "在数据库更新完番组信息后，一键同步到站点数据并校验构建结果。",
  params: {
    min_year: {
      type: "integer",
      description: "导出的最早年份（默认 2018）。",
      default: 2018,
    },
    default_season: {
      type: "string",
      description: "可选：强制指定首页默认季度（如 2027-01）；留空则按当前日期自动选择。",
      default: "",
    },
    default_movie_year: {
      type: "string",
      description: "可选：强制指定剧场版默认年份（如 2027）；留空则自动选择。",
      default: "",
    },
    ghpages_build: {
      type: "boolean",
      description: "是否按 GitHub Pages 配置（lunet -d ghpages=1 build）做构建校验。",
      default: true,
    },
    run_tests: {
      type: "boolean",
      description: "是否在构建后运行 Python 与 JS 单元测试。",
      default: true,
    },
  },
  steps: [
    { id: "export", title: "从 PostgreSQL 导出站点数据" },
    { id: "verify", title: "Lunet 构建与单测校验", after: ["export"] },
    { id: "report", title: "汇总变更状态", after: ["verify"] },
  ],
};

const minYear = Number(args.min_year ?? meta.params.min_year.default);
if (!Number.isInteger(minYear) || minYear < 1900 || minYear > 2100) {
  throw new Error(`min_year 无效: ${args.min_year}`);
}

const defaultSeason = String(args.default_season ?? meta.params.default_season.default).trim();
if (defaultSeason && !/^\d{4}-(01|04|07|10)$/.test(defaultSeason)) {
  throw new Error(`default_season 必须为 YYYY-01/04/07/10 格式，收到: ${defaultSeason}`);
}

const defaultMovieYear = String(args.default_movie_year ?? meta.params.default_movie_year.default).trim();
if (defaultMovieYear && !/^\d{4}$/.test(defaultMovieYear)) {
  throw new Error(`default_movie_year 必须为 YYYY 格式，收到: ${defaultMovieYear}`);
}

const ghpagesBuild = Boolean(args.ghpages_build ?? meta.params.ghpages_build.default);
const runTests = Boolean(args.run_tests ?? meta.params.run_tests.default);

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

const exportOut = await step("export", async () => {
  const parts = ["python", "scripts/export_schedule.py", "--min-year", String(minYear)];
  if (defaultSeason) {
    parts.push("--default-season", psQuote(defaultSeason));
  }
  if (defaultMovieYear) {
    parts.push("--default-movie-year", psQuote(defaultMovieYear));
  }
  const res = await tools.shell_command({ command: parts.join(" ") });
  const text = commandText(res);
  if (commandExitCode(res) !== 0) {
    throw new Error(`导出脚本执行失败:\n${text}`);
  }
  present(["### 导出输出", "```text", text, "```"].join("\n"));
  return text;
});

const verifyResult = await step("verify", async () => {
  const buildCmd = ghpagesBuild
    ? "Push-Location site; try { lunet -d ghpages=1 build } finally { Pop-Location }"
    : "Push-Location site; try { lunet build } finally { Pop-Location }";
  const buildRes = await tools.shell_command({ command: buildCmd });
  const buildText = commandText(buildRes);
  if (commandExitCode(buildRes) !== 0) {
    throw new Error(`Lunet 构建失败:\n${buildText}`);
  }

  let pyTestOk = null;
  let jsTestOk = null;
  if (runTests) {
    const pyRes = await tools.shell_command({ command: "python -m unittest discover -s tests -v" });
    if (commandExitCode(pyRes) !== 0) {
      throw new Error(`Python 单测失败:\n${commandText(pyRes)}`);
    }
    pyTestOk = true;

    const jsRes = await tools.shell_command({ command: "node --test tests/schedule.test.mjs" });
    if (commandExitCode(jsRes) !== 0) {
      throw new Error(`JS 单测失败:\n${commandText(jsRes)}`);
    }
    jsTestOk = true;
  }

  return { buildText, pyTestOk, jsTestOk };
});

return step("report", async () => {
  const gitRes = await tools.shell_command({ command: "git status --short" });
  const statusText = commandExitCode(gitRes) === 0 ? commandText(gitRes) : "";
  const changedLines = statusText ? statusText.split(/\r?\n/).filter(Boolean) : [];

  const md = [
    "## PostgreSQL 导出与构建校验完成",
    "",
    `- Lunet 构建：通过（${ghpagesBuild ? "`ghpages=1`" : "本地模式"}）`,
    `- 单元测试：${runTests ? "Python & JS 全部通过" : "已跳过"}`,
    `- 工作区变更：**${changedLines.length}** 项`,
  ];

  if (changedLines.length > 0) {
    const preview = changedLines.slice(0, 30);
    md.push("", "```text", ...preview);
    if (changedLines.length > preview.length) {
      md.push(`... 其余 ${changedLines.length - preview.length} 项`);
    }
    md.push("```");
    md.push("", "> 确认变更无误后提交并 `git push origin master` 即可触发 GitHub Pages 自动发布。");
  } else {
    md.push("", "站点数据与当前工作区一致，无新变更。");
  }

  present(md.join("\n"));
  return {
    exportOut,
    verified: verifyResult,
    changedCount: changedLines.length,
    changedFiles: changedLines,
  };
});
