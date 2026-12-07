# 外部无库定时采集任务契约

本文档定义**无法访问 私有 PostgreSQL** 的外部/云端定时任务与本仓库之间的标准输入输出契约，确保采集结果能一键通过 [ingest_external.py](../scripts/ingest_external.py) 校验并转为 [apply_plan.py](../scripts/apply_plan.py) 守卫变更单。

---

## 1. 公开目标清单（输入）

每次 `export_schedule.py` 导出并推送到 `master` 后，站点会自动更新公开目标清单：

- **GitHub Pages**：`https://mirimirim.github.io/bgm-list/watchlist.json`
- **GitHub Raw（备用）**：`https://raw.githubusercontent.com/MIRIMIRIM/bgm-list/master/site/watchlist.json`

### 清单结构

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-07T10:23:25+09:00",
  "default_season": "2027-01",
  "window_seasons": ["2027-01", "2027-04", "2027-07", "2027-10"],
  "total_items": 166,
  "items": [
    {
      "id": "4fb978cca704",
      "title": "カラダにイイ男",
      "title_zh": null,
      "category": "TVA",
      "bucket": "2027-01",
      "time_begin": "2026-12-11",
      "episode": null,
      "cour_type": null,
      "broadcast_slot": "AnimeFesta",
      "missing_fields": ["time_begin_clock", "episode", "title_zh"],
      "bgm_id": 699329,
      "syoboi_tid": null,
      "official_site": "https://karadaniiiotoko.af-original.com/",
      "official_x": "https://x.com/karadanii_anime"
    }
  ]
}
```

- 仅收录**当季及未来季度、未来年份 TBA、以及近一年及未来年份（`current_year - 1` 起）的剧场版/OVA** 中至少缺失一项关键字段的条目。
- 字段按作品类型区分：TV/WEB/TBA 条目附带 `episode`、`cour_type`、`broadcast_slot` 现值（已有值时外部任务可跳过重复查证，不含 `web`/`disc_release`）；剧场版/OVA 条目附带 `web`（最快配信日期）与 `disc_release`（日本 BD 发售日期），并在 `missing_fields` 中追踪 `release_date`、`web`、`disc_release`。已有 `broadcast_note` 时也会附带。
- 每次正式表落库并重新导出后，已补齐的条目会自动移出 `watchlist.json`，避免重复抓取。

---

## 2. 标准发现输出契约（输出）

外部任务每天只输出**本次新查到且有明确出处 URL** 的条目；没有任何新发现时输出空数组 `[]`。支持 **JSON 数组**、`{"findings": [...]}`、**JSONL**，或直接包裹在 Markdown ```` ```json ... ``` ```` 代码块中（[ingest_external.py](../scripts/ingest_external.py) 会自动提取）。

```json
[
  {
    "db_title": "あかね噺 2期",
    "field": "episode",
    "value": "12",
    "evidence_url": "https://akanebanashi-anime.com/bd/",
    "evidence_quote": "Blu-ray 全3巻（各巻4話収録・全12話）",
    "confidence": "high",
    "source": "dot-bd-check",
    "checked_at": "2026-12-07"
  },
  {
    "db_title": "エレキシード",
    "field": "time_begin",
    "value": "2027-04-04 24:30:00",
    "evidence_url": "https://eleceed-anime.jp/onair/",
    "evidence_quote": "2027年4月4日（日）24:30よりTOKYO MXほかにて放送開始",
    "confidence": "high",
    "source": "onair-check",
    "checked_at": "2026-12-07"
  },
  {
    "db_title": "劇場版 薬屋のひとりごと 亡妃の秘宝",
    "field": "disc_release",
    "value": "2027-06-23",
    "evidence_url": "https://kusuriyanohitorigoto.jp/movie/bd/",
    "evidence_quote": "Blu-ray＆DVD 2027年6月23日(水)発売決定",
    "confidence": "high",
    "source": "movie-release-check",
    "checked_at": "2026-12-07"
  }
]
```

### 字段规范与校验规则

| 字段名 (`field`) | 目标列 | 值格式与口径要求 |
| --- | --- | --- |
| `episode` | `episode` | 正整数字符串（如 `"12"`、`"24"`）。优先取官网 BD/DVD 全卷收录总数或官方宣布总集数，**禁止猜测**。 |
| `time_begin` | `time_begin` | **日本最速首播时间（30h 制 JST）**：精确到分用 `YYYY-MM-DD HH:MM:00`（深夜 `00:00–05:59` 折算为前一日 `24:00–29:59`），仅知日期用 `YYYY-MM-DD`，仅知月份/季度用 `YYYY-MM-31`。若 AT-X 或先行配信早于地上波，以**最速时间**为准。 |
| `cour_type` | `cour_type` | 严格枚举：`2cour`、`split_2cour_1`、`split_2cour_2`、`3cour`、`split_3cour_1`、`split_3cour_2`、`split_3cour_3`、`4cour`、`long`（>1 年长期播出）。 |
| `release_mode` | `release_mode` | 严格枚举：`binge`（全集上线）、`batch`（分批上线）、`daily`（日更）、`monthly`（月更）。普通周更留空不要填。 |
| `broadcast_slot` | `broadcast_slot` | 常见 TV 档期名，如 `ノイタミナ`、`+Ultra`、`スーパーアニメイズムTURBO`、`スーパーアニメイズム`、`アニメイズム`、`NUMAnimation`、`IMAnimation`、`フラアニ`、`ANiMAZiNG!!!`、`アガルアニメ`、`日5`。 |
| `stream_platform` | `stream_platform` | **仅限纯网络独占（`WEB`）或全集上线（`binge`）**，如 `Netflix`、`Disney+`、`Prime Video`、`YouTube`、`ABEMA`。**正常 TV 播出的番剧不要标注 Netflix / Disney+。** |
| `broadcast_note` | `broadcast_note` | 简短中文说明（≤25 字），如 `初回1小时特别篇`、`第5集起延期1周`、`全3季分割·后2季连续`。 |
| `title_zh` / `title_chi` | `title_chi` | 确定译名或官方中文名。 |
| `official_site` | `official_site` | 规范 `https://...` 官网链接。 |
| `official_x` / `official_twi` | `official_twi` | 规范 `https://x.com/<handle>` 官 X 链接。 |
| `web` / `streaming_date` | `web` | **仅限剧场版 / OVA**：日本最快网络配信日期（`YYYY-MM-DD`，含见放题独占、Prime Video / Netflix / U-NEXT 等最速正片配信，不含先行预告）。 |
| `web_note` | `web_note` | **仅限剧场版 / OVA**：配信日期补充说明（≤25 字，如 `3/18限时免费公开，常规配信 2026/11/01`）。 |
| `disc_release` / `bd_release` | `disc_release` | **仅限剧场版 / OVA**：日本 Blu-ray / DVD 最早可购发售日期（`YYYY-MM-DD`，以日本本土发售日为准）。若有早于一般发售的剧场先行版 BD，`disc_release` 填较早的剧场先行日，并附带一条 `broadcast_note` 注明 `剧场先行BD，一般发售 YYYY/MM/DD`。 |

### 置信度分级 (`confidence`)

- **`high`**：直接来自作品官网（OnAir / BD 商品页 / News）、官方 X 账号、电视台官方节目表。`ingest_external.py` 会将空列补全与占位日期细化直接放入待执行更新单。
- **`medium`**：来自权威媒体转载（Natalie、Oricon、Animate Times 等）或非官方百科。默认进入复核清单（`--min-confidence medium` 时才进入更新单）。
- **`low`**：传闻、未官宣或仅有模糊线索。永远进入复核清单，不进入自动更新单。

---

## 3. 可以直接使用的定时任务 Prompt 模板

### 任务 A：官网 BD / DVD 集数巡检（建议每 2–3 天运行）

```text
你是一个日本动画信息采集助手。请执行以下只读巡检任务：

1. 拉取目标清单：https://mirimirim.github.io/bgm-list/watchlist.json
2. 筛选 bucket 为当前季或下一季、且 missing_fields 包含 "episode"、且已有 official_site 的条目。
3. 依次访问每部作品的官网（重点查看 Blu-ray / DVD / Disc / Products / Goods 页面）或官方 X：
   - 仅当官网明确列出全卷 BD/DVD 卷数与每卷收录话数（例如「全3巻・各巻4話収録」→ 12），或官方明确宣布总集数时才记录。
   - 若同时明确提到「連続2クール」「分割2クール」「初回1時間スペシャル」等，也分别输出对应的 cour_type 或 broadcast_note 条目。
   - 找不到确凿依据的条目直接跳过，绝不猜测。
4. 仅输出一个 JSON 数组（无新发现则输出 []），每条包含：
   db_title（严格照抄 watchlist.json 的 title）、field、value、evidence_url、evidence_quote（原文关键句）、confidence（high/medium/low）、source（填 "dot-bd-check"）、checked_at（YYYY-MM-DD）。
```

### 任务 B：下季定档时间与官 X 变更巡检（建议每天运行）

```text
你是一个日本动画排期巡检助手。请执行以下只读巡检任务：

1. 拉取目标清单：https://mirimirim.github.io/bgm-list/watchlist.json
2. 筛选 missing_fields 包含 "time_begin_clock" 或 "time_begin_date" 的当季/下季/未来 TBA 条目，重点查看其 official_site（OnAir/放送情報页）与 official_x 最新公告。
3. 提取以下确定信息（无确凿官方出处直接跳过）：
   - time_begin：日本最速首播时间，使用 30h 制 JST（00:00–05:59 折算为前一日 24:00–29:59），精确到分格式 YYYY-MM-DD HH:MM:00；若 AT-X 或先行配信早于地上波，取最速时间并在 evidence_quote 注明电视台/平台。
   - broadcast_slot：若官宣属于 ノイタミナ/+Ultra/スーパーアニメイズムTURBO/IMAnimation/フラアニ/日5 等固定档期。
   - broadcast_note：若有初回1小时SP、停播延期、特别篇等重要排期变动。
   - stream_platform：仅当作品为纯网络独占（WEB）或全集上线（binge）时填写，正常 TV 播出不要填写。
4. 仅输出一个 JSON 数组（无新发现则输出 []），每条包含：
   db_title（严格照抄 watchlist.json 的 title）、field、value、evidence_url、evidence_quote、confidence（high/medium/low）、source（填 "onair-check"）、checked_at（YYYY-MM-DD）。
```

### 任务 C：剧场版 / OVA 最快配信日期与日本 BD 发售日期巡检（建议每周运行）

```text
你是一个日本动画剧场版/OVA 发行信息巡检助手。请执行以下只读巡检任务：

1. 拉取目标清单：https://mirimirim.github.io/bgm-list/watchlist.json
2. 筛选 category 为 "MOV" 或 "OVA"（bucket 为 movies-YYYY）、且 missing_fields 包含 "web" 或 "disc_release" 的已上映/近期上映条目。
3. 依次核查其 official_site（News / Blu-ray / 配信情報页）、official_x 或主流日区平台（Prime Video / Netflix / U-NEXT / dアニメストア / Amazon.co.jp）：
   - web：日本本土最早正片网络配信开始日期（YYYY-MM-DD，若是租赁/购买先行配信或限时免费公开且官方公布日期，请在 evidence_quote 注明平台与配信形式，必要时可附带一条 field="web_note" 简短说明；仅预告片/特别节目不算）。
   - disc_release：日本本土 Blu-ray / DVD 最早可购发售日期（YYYY-MM-DD，以日版发售日为准）；若存在早于一般发售的剧场先行版 BD，disc_release 填较早的剧场先行日，并同时输出一条 field="broadcast_note" 填「剧场先行BD，一般发售 YYYY/MM/DD」。
   - 若同时发现原本未定档的剧场版公布了上映日期，可额外输出一条 field="time_begin"（YYYY-MM-DD）。
   - 无确凿官方出处直接跳过，绝不猜测。
4. 仅输出一个 JSON 数组（无新发现则输出 []），每条包含：
   db_title（严格照抄 watchlist.json 的 title）、field、value、evidence_url、evidence_quote、confidence（high/medium/low）、source（填 "movie-release-check"）、checked_at（YYYY-MM-DD）。
```

---

## 4. 本机验收与落库命令

将输出保存到 `work/external_findings.json`（或 `.md` / `.jsonl`）后，在可访问数据库环境下执行：

```powershell
# 1. 校验外部发现并与 PostgreSQL 现值比对，生成更新单 + 复核单（只读）
python scripts/ingest_external.py work/external_findings.json `
  --out work/external_update_plan.tsv `
  --review-out work/external_review.tsv

# 2. 守卫干跑预览（只读）
python scripts/apply_plan.py --plan work/external_update_plan.tsv

# 3. 人工确认无误后正式落库并自动验证
python scripts/apply_plan.py --plan work/external_update_plan.tsv --run

# 4. 重导站点数据与 watchlist.json，构建验证后提交推送
python scripts/export_schedule.py
Push-Location site; lunet -d ghpages=1 build; Pop-Location
```
