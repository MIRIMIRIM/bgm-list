#!/usr/bin/env python3
"""Stage 1: Match anime_list entries against Bangumi Archive (subject.jsonlines) and output proposal TSV.

- Reads DB connection from env.txt / PG* env vars (read-only).
- Automatically fetches & caches latest Bangumi Archive via bgm_archive.py when --dump is omitted.
- Indexes both primary Bangumi names and infobox aliases (别名), plus supports title_eng lookup.
- Outputs UTF-8-SIG TSV proposal for human review before apply_plan.py.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import difflib
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bgm_archive import DEFAULT_CACHE_DIR, resolve_subject_jsonlines  # noqa: E402
from db_config import connect_db  # noqa: E402

PLAT_BY_ATYPE = {"TVA": 1, "OVA": 2, "OAD": 2, "MOV": 3, "WEB": 5, "TVSP": 1, "SP": 1}
KATA_TRANS = str.maketrans("ァィゥェォッャュョ", "アイウエオツヤユヨ")
SEASON_RE = re.compile(
    r"(?:第\s*(\d+)\s*[期季幕]|(\d+)\s*[期季]|season\s*(\d+)|(\d+)(?:st|nd|rd|th)\s*season)",
    re.IGNORECASE,
)
SUBTITLE_SPLIT_RE = re.compile(r"[～〜~―ー\-－:：『「]")
JP_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
JP_MONTH_RE = re.compile(r"(\d{4})年(\d{1,2})月")
JP_SEASON_RE = re.compile(r"(\d{4})年?\s*([冬春夏秋])")
JP_YEAR_RE = re.compile(r"(\d{4})年")
SEASON_TO_PLACEHOLDER_MM = {"冬": "01", "春": "04", "夏": "07", "秋": "10"}
EP_INFOBOX_RE = re.compile(r"\|话数=\s*(\d+)")
TB_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$")
def build_tba_sql_clause(min_year: int | None = None) -> str:
    yr = min_year if min_year is not None else dt.date.today().year
    return (
        f"(time_begin LIKE '2099-%%' OR "
        f"(time_begin >= '{yr:04d}-12-31' AND time_begin LIKE '%%-12-31' AND length(time_begin) = 10))"
    )
WD_NAMES = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

PROPOSAL_FIELDS = [
    "db_title",
    "old_time_begin",
    "atype",
    "tv_scope",
    "match",
    "bgm_id",
    "new_bgm_id",
    "bgm_name",
    "bgm_date",
    "weekday",
    "new_title_chi",
    "new_episode",
    "new_time_begin_date",
    "new_official_site",
    "new_official_twi",
    "note",
    "alts",
]


def norm_title(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def loose_title(text: str) -> str:
    return re.sub(r"[^a-z0-9一-龯ぁ-んァ-ヴー々〆ヶ〇]", "", norm_title(text))


def katamod_title(text: str) -> str:
    return loose_title(text).translate(KATA_TRANS)


def extract_season_tag(text: str) -> str:
    m = SEASON_RE.search(unicodedata.normalize("NFKC", text or ""))
    if not m:
        return ""
    num = next(g for g in m.groups() if g)
    return f"s{int(num)}"


def season_norm_title(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text or "")
    replaced = SEASON_RE.sub(lambda m: f"s{int(next(g for g in m.groups() if g))}", nfkc)
    return loose_title(replaced).translate(KATA_TRANS)


def main_head_key(text: str) -> str:
    """Leading title stem before subtitle delimiters + optional season tag."""
    nfkc = unicodedata.normalize("NFKC", text or "").strip()
    season = extract_season_tag(nfkc)
    head = SUBTITLE_SPLIT_RE.split(nfkc, 1)[0]
    head = SEASON_RE.sub("", head)
    stem = loose_title(head).translate(KATA_TRANS)
    if len(stem) < 2:
        return ""
    return f"{stem}|{season}"


def clean_http_url(url: str | None) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    if "://" not in cleaned and re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(/.*)?$", cleaned):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        if parsed.netloc.lower() in ("x.com", "www.x.com", "twitter.com", "www.twitter.com") and parsed.query:
            cleaned = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        return cleaned
    return ""


def extract_infobox_aliases(infobox: str) -> list[str]:
    m = re.search(r"\|别名=\s*\{([^}]*)\}", infobox or "")
    if not m:
        return []
    aliases: list[str] = []
    for raw in re.findall(r"\[([^\]]+)\]", m.group(1)):
        parts = raw.split("|", 1)
        val = (parts[1] if len(parts) == 2 else parts[0]).strip()
        if val:
            aliases.append(val)
    return aliases


def parse_infobox(infobox: str) -> dict[str, Any]:
    text = infobox or ""

    def field(*names: str) -> str:
        for name in names:
            m = re.search(r"\|" + name + r"=\s*\{([^}]*)\}", text)
            if m and m.group(1).strip():
                u = re.search(r"(https?://[^\]\s|]+)", m.group(1))
                if u:
                    return u.group(1).strip()
            m = re.search(r"\|" + name + r"=\s*([^\r\n|}]*)", text)
            if m and m.group(1).strip():
                return m.group(1).strip()
        return ""

    x_links = re.findall(r"\[([^|\]]*)\|(https?://(?:x\.com|twitter\.com)/[^\]\s]+)\]", text)
    x_url = x_links[0][1].strip() if x_links else ""
    if not x_url:
        m_x = re.search(r"\|(?:X|Twitter|官方X|官方Twitter)=\s*(https?://(?:x\.com|twitter\.com)/[^\r\n|}\s]+)", text, re.I)
        if m_x:
            x_url = m_x.group(1).strip()

    return {
        "onair": field("放送开始"),
        "premiere": field("上映年度", "上映日期"),
        "weekday": field("放送星期"),
        "site": clean_http_url(field("官方网站", "官方主页", "官网")),
        "x": clean_http_url(x_url),
        "aliases": extract_infobox_aliases(text),
    }


def jp_date_to_iso(txt: str | None) -> str:
    m = JP_DATE_RE.search(txt or "")
    if not m:
        return ""
    try:
        return dt.date(*map(int, m.groups())).isoformat()
    except ValueError:
        return ""


def jp_fuzzy_placeholder(txt: str | None, *, current_year: int | None = None) -> str:
    """Extract YYYY-MM-31 or YYYY-12-31 placeholder from partial Japanese dates like '2027年4月' or '2027年春'."""
    raw = txt or ""
    m_mo = JP_MONTH_RE.search(raw)
    if m_mo:
        y, mo = int(m_mo.group(1)), int(m_mo.group(2))
        if 2018 <= y <= 2050 and 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}-31"
    m_se = JP_SEASON_RE.search(raw)
    if m_se:
        y = int(m_se.group(1))
        if 2018 <= y <= 2050:
            return f"{y:04d}-{SEASON_TO_PLACEHOLDER_MM[m_se.group(2)]}-31"
    if current_year == 2099:
        m_yr = JP_YEAR_RE.search(raw)
        if m_yr:
            y = int(m_yr.group(1))
            if 2018 <= y <= 2050:
                return f"{y:04d}-12-31"
    return ""


def classify_db_time_begin(tb: str | None) -> tuple[str, dt.date | None]:
    raw = (tb or "").strip()
    m = TB_RE.match(raw)
    if not m:
        return "invalid-format", None
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    has_time = m.group(4) is not None
    try:
        date_obj = dt.date(year, month, day)
    except ValueError:
        return "invalid-date", None
    if not has_time and day == 31:
        return "placeholder-date", date_obj
    return ("full" if has_time else "date-only"), date_obj


def load_anime_subjects(subject_file: Path) -> tuple[list[dict[str, Any]], int]:
    subjects: list[dict[str, Any]] = []
    n_lines = 0
    with subject_file.open("r", encoding="utf-8") as f:
        for line in f:
            n_lines += 1
            if '"type":2,' not in line[:45]:
                continue
            obj = json.loads(line)
            if obj.get("type") != 2:
                continue
            infobox = obj.get("infobox") or ""
            eps_raw = obj.get("eps")
            eps = int(eps_raw) if isinstance(eps_raw, int) and eps_raw > 0 else None
            if eps is None:
                m_ep = EP_INFOBOX_RE.search(infobox)
                if m_ep and int(m_ep.group(1)) > 0:
                    eps = int(m_ep.group(1))
            subjects.append(
                {
                    "id": obj["id"],
                    "name": obj.get("name") or "",
                    "name_cn": obj.get("name_cn") or "",
                    "date": obj.get("date") or "",
                    "platform": obj.get("platform"),
                    "eps": eps,
                    "nsfw": bool(obj.get("nsfw")),
                    "meta_tags": obj.get("meta_tags") or [],
                    "infobox": infobox,
                    "aliases": extract_infobox_aliases(infobox),
                }
            )
    return subjects, n_lines


def build_subject_index(
    subjects: list[dict[str, Any]],
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    list[tuple[str, int]],
]:
    primary_idx: dict[str, list[dict[str, Any]]] = {}
    alias_idx: dict[str, list[dict[str, Any]]] = {}
    head_idx: dict[str, list[dict[str, Any]]] = {}
    norm_list: list[tuple[str, int]] = []

    for i, s in enumerate(subjects):
        name = s["name"]
        for key in {
            norm_title(name),
            loose_title(name),
            norm_title(name).replace("第", ""),
            katamod_title(name),
            season_norm_title(name),
        }:
            if key:
                primary_idx.setdefault(key, []).append(s)

        hk = main_head_key(name)
        if hk:
            head_idx.setdefault(hk, []).append(s)

        for alt in [s["name_cn"], *s["aliases"]]:
            if not alt:
                continue
            for key in {norm_title(alt), loose_title(alt), season_norm_title(alt)}:
                if key:
                    alias_idx.setdefault(key, []).append(s)

        norm_list.append((season_norm_title(name), i))

    norm_list.sort(key=lambda item: item[0])
    return primary_idx, alias_idx, head_idx, norm_list


def find_candidates(
    title: str,
    title_eng: str | None,
    subjects: list[dict[str, Any]],
    primary_idx: dict[str, list[dict[str, Any]]],
    alias_idx: dict[str, list[dict[str, Any]]],
    head_idx: dict[str, list[dict[str, Any]]],
    norm_list: list[tuple[str, int]],
) -> list[tuple[dict[str, Any], str]]:
    cands: dict[int, tuple[dict[str, Any], str]] = {}

    keys = [
        norm_title(title),
        loose_title(title),
        norm_title(title).replace("第", ""),
        katamod_title(title),
        season_norm_title(title),
    ]
    for k in keys:
        if not k:
            continue
        for s in primary_idx.get(k, []):
            cands.setdefault(id(s), (s, "exact"))
        if len(cands) >= 6:
            break

    # Secondary check against infobox aliases & English title if no primary exact match
    if not cands:
        alt_queries = [title]
        if title_eng:
            alt_queries.append(title_eng)
        for q in alt_queries:
            for k in (norm_title(q), loose_title(q), season_norm_title(q)):
                if not k:
                    continue
                for s in primary_idx.get(k, []):
                    cands.setdefault(id(s), (s, "exact-eng" if q == title_eng else "exact"))
                for s in alias_idx.get(k, []):
                    cands.setdefault(id(s), (s, "alias"))

    # Tertiary check: leading title stem + season tag (catches omitted subtitles like 欠けた月のメルセデス)
    if not cands:
        hk = main_head_key(title)
        if hk:
            for s in head_idx.get(hk, []):
                cands.setdefault(id(s), (s, "prefix"))

    # Fuzzy fallback on season-normalized primary Japanese title
    if not cands:
        target = season_norm_title(title)
        scored: list[tuple[float, dict[str, Any]]] = []
        for nl, i in norm_list:
            if not nl or abs(len(nl) - len(target)) > 12:
                continue
            sm = difflib.SequenceMatcher(None, target, nl)
            if sm.real_quick_ratio() < 0.55 or sm.quick_ratio() < 0.55:
                continue
            ratio = sm.ratio()
            if ratio >= 0.55:
                scored.append((ratio, subjects[i]))
        scored.sort(key=lambda x: -x[0])
        for ratio, s in scored[:8]:
            cands.setdefault(id(s), (s, f"fuzzy{ratio:.2f}"))

    return list(cands.values())[:8]


def rank_candidate(
    item: tuple[dict[str, Any], str],
    db_title: str,
    db_date: dt.date | None,
    atype: str,
) -> float:
    s, mth = item
    if mth in ("exact", "exact-eng"):
        base = 4.0
    elif mth == "alias":
        base = 3.5
    elif mth == "prefix":
        base = 3.0
    else:
        base = float(re.sub(r"^fuzzy", "", mth) or 0.0)

    # Upcoming Bangumi entries often have empty date until airdate is announced;
    # for 2099 TBA rows, penalize pre-2020 historical entries so remakes/sequels don't match ancient works.
    date_penalty = 8.0
    if db_date and db_date.year < 2099 and s["date"]:
        try:
            date_penalty = min(abs((dt.date.fromisoformat(s["date"]) - db_date).days), 400) / 10.0
        except ValueError:
            pass
    elif db_date and db_date.year >= 2099 and s["date"]:
        try:
            sy = int(s["date"][:4])
            date_penalty = 2.0 if sy >= 2024 else (12.0 if sy >= 2018 else 30.0)
        except ValueError:
            pass

    want_plat = PLAT_BY_ATYPE.get((atype or "").upper())
    plat_bonus = 2.0 if want_plat and want_plat == s["platform"] else (-2.0 if want_plat and s["platform"] else 0.0)

    # Penalize season mismatch (e.g. DB asks for s2 but candidate is s1/untagged)
    db_season = extract_season_tag(db_title)
    bgm_season = extract_season_tag(s["name"])
    season_bonus = 2.0 if (db_season and db_season == bgm_season) else (-3.0 if db_season != bgm_season else 0.0)

    return -(base + plat_bonus + season_bonus - date_penalty)


def generate_proposals(
    db_rows: list[tuple[Any, ...]],
    subjects: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    primary_idx, alias_idx, head_idx, norm_list = build_subject_index(subjects)
    by_id = {s["id"]: s for s in subjects}
    out: list[dict[str, Any]] = []
    no_match: list[dict[str, Any]] = []

    for raw_row in db_rows:
        title, chi, eng, tb, _week, atype, site, twi = raw_row[:8]
        db_bgm_id = raw_row[8] if len(raw_row) > 8 else None
        db_episode = raw_row[9] if len(raw_row) > 9 else None
        chi = (chi or "").strip()
        eng = (eng or "").strip()
        site = (site or "").strip()
        twi = (twi or "").strip()
        atype_u = (atype or "").strip().upper()
        tb_status, dbd = classify_db_time_begin(tb)

        entry: dict[str, Any] = {
            "db_title": title,
            "old_time_begin": tb,
            "atype": atype_u,
            "tv_scope": 0 if atype_u in ("MOV", "OVA", "OAD") else 1,
            "match": "NONE",
            "bgm_id": "",
            "new_bgm_id": "",
            "bgm_name": "",
            "bgm_date": "",
            "weekday": "",
            "new_title_chi": "",
            "new_episode": "",
            "new_time_begin_date": "",
            "new_official_site": "",
            "new_official_twi": "",
            "note": "",
            "alts": "",
        }

        if db_bgm_id is not None and db_bgm_id in by_id:
            cands = [(by_id[db_bgm_id], "stored-id")]
        else:
            cands = find_candidates(title, eng or None, subjects, primary_idx, alias_idx, head_idx, norm_list)
            cands.sort(key=lambda item: rank_candidate(item, title, dbd, atype_u))

        if not cands:
            no_match.append(entry)
            out.append(entry)
            continue

        s, mth = cands[0]
        info = parse_infobox(s["infobox"])
        entry.update(
            match=mth,
            bgm_id=s["id"],
            new_bgm_id="" if db_bgm_id == s["id"] else s["id"],
            bgm_name=s["name"],
            bgm_date=s["date"],
            weekday=info["weekday"],
            alts=" | ".join(f"#{c[0]['id']} {c[0]['name']}({c[0]['date']})" for c in cands[1:5]),
        )

        if mth.startswith("fuzzy"):
            entry["note"] += f"模糊匹配({mth})需人工确认; "

        if not chi:
            if s["name_cn"] and s["name_cn"] != s["name"]:
                entry["new_title_chi"] = s["name_cn"]
            else:
                entry["note"] += "bgm无中文名; "

        bgm_eps = s.get("eps")
        if db_episode is None and entry["tv_scope"] == 1 and isinstance(bgm_eps, int) and 1 <= bgm_eps <= 200:
            entry["new_episode"] = bgm_eps

        bgm_iso = jp_date_to_iso(info["onair"]) or jp_date_to_iso(info["premiere"]) or s["date"]
        if not bgm_iso and tb_status == "placeholder-date" and dbd:
            bgm_iso = jp_fuzzy_placeholder(
                info["onair"] or info["premiere"],
                current_year=dbd.year,
            )
        if tb_status in ("invalid-format", "invalid-date"):
            entry["new_time_begin_date"] = bgm_iso
            entry["note"] += f"time_begin原值非法({tb_status}); "
        elif tb_status in ("date-only", "placeholder-date"):
            if bgm_iso and bgm_iso != (dbd.isoformat() if dbd else ""):
                is_ancient_false_hit = (
                    tb_status == "placeholder-date"
                    and mth not in ("stored-id", "exact")
                    and bgm_iso < "2018-01-01"
                )
                if is_ancient_false_hit:
                    entry["note"] += f"忽略过旧候选日期({bgm_iso}); "
                elif tb_status == "placeholder-date" and dbd and dbd.year >= 2099:
                    entry["new_time_begin_date"] = bgm_iso
                    entry["note"] += "TBA定档转正; "
                elif tb_status == "placeholder-date" and dbd and dbd.month == 12 and not bgm_iso.endswith("-12-31"):
                    if mth not in ("stored-id", "exact") and bgm_iso[:4] < str(dbd.year):
                        entry["note"] += f"候选年份早于占位年({bgm_iso}),需人工确认; "
                    else:
                        entry["new_time_begin_date"] = bgm_iso
                        entry["note"] += "TBA年份定档细化; "
                elif not bgm_iso.endswith("-31"):
                    entry["new_time_begin_date"] = bgm_iso
                    if tb_status == "date-only" and dbd:
                        try:
                            diff_days = abs((dt.date.fromisoformat(bgm_iso) - dbd).days)
                            if diff_days > 30:
                                entry["note"] += f"日期相差{diff_days}天(db={dbd.isoformat()},bgm={bgm_iso}),需复核; "
                        except ValueError:
                            pass
        else:
            if dbd and bgm_iso and dbd.isoformat() != bgm_iso:
                entry["note"] += f"日期不一致(db={dbd.isoformat()},bgm={bgm_iso}),需人工判断; "

        if dbd and tb_status != "placeholder-date" and info["weekday"] in WD_NAMES:
            if WD_NAMES[dbd.weekday()] != info["weekday"]:
                entry["note"] += f"星期不一致(db={WD_NAMES[dbd.weekday()]},bgm={info['weekday']}); "

        if not site and info["site"]:
            entry["new_official_site"] = info["site"]
        if not twi and info["x"]:
            entry["new_official_twi"] = info["x"]

        out.append(entry)

    cnt_bgm = Counter(e["bgm_id"] for e in out if e["bgm_id"])
    for e in out:
        if e["bgm_id"] and cnt_bgm[e["bgm_id"]] > 1:
            e["note"] += f"多行匹配同一bgm条目x{cnt_bgm[e['bgm_id']]},疑似重复行; "

    return out, no_match


def main() -> None:
    parser = argparse.ArgumentParser(description="Match anime_list rows against Bangumi Archive.")
    parser.add_argument("time1", help="Start date inclusive (YYYY-MM-DD), e.g. 2026-12-01")
    parser.add_argument("time2", help="End date exclusive (YYYY-MM-DD), e.g. 2027-04-01")
    parser.add_argument("--dump", type=Path, default=None, help="Local dump dir or subject.jsonlines")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--env", type=Path, default=Path("env.txt"))
    parser.add_argument("--out", type=Path, default=Path("work/bgm_proposal.tsv"))
    parser.add_argument("--include-tba", action="store_true", help="Also scan TBA/year-placeholder rows (2099-%% or YYYY-12-31)")
    parser.add_argument("--refresh", action="store_true", help="Force re-download latest Bangumi Archive")
    args = parser.parse_args()

    subject_file = resolve_subject_jsonlines(
        dump_path=args.dump, cache_dir=args.cache_dir, refresh=args.refresh
    )

    with connect_db(args.env, read_only=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'anime_list' AND column_name = 'bgm_id'
                LIMIT 1
                """
            )
            bgm_id_expr = "bgm_id" if cur.fetchone() is not None else "NULL::integer"
            tba_or = f" OR {build_tba_sql_clause()}" if args.include_tba else ""
            cur.execute(
                f"""
                SELECT title, title_chi, title_eng, time_begin, week, atype,
                       official_site, official_twi, {bgm_id_expr}, episode
                FROM anime_list
                WHERE (time_begin >= %s AND time_begin < %s){tba_or}
                ORDER BY time_begin ASC, title ASC
                """,
                (args.time1, args.time2),
            )
            db_rows = cur.fetchall()
    print(f"DB rows in [{args.time1}, {args.time2}){' + TBA' if args.include_tba else ''}: {len(db_rows)}")

    subjects, n_lines = load_anime_subjects(subject_file)
    print(f"Scanned {n_lines} lines, anime subjects (type=2): {len(subjects)}")

    proposals, no_match = generate_proposals(db_rows, subjects)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, delimiter="\t", fieldnames=PROPOSAL_FIELDS)
        writer.writeheader()
        writer.writerows(proposals)

    n_chi = sum(1 for e in proposals if e["new_title_chi"])
    n_ep = sum(1 for e in proposals if e["new_episode"])
    n_bid = sum(1 for e in proposals if e["new_bgm_id"])
    n_tb = sum(1 for e in proposals if e["new_time_begin_date"])
    n_site = sum(1 for e in proposals if e["new_official_site"])
    n_twi = sum(1 for e in proposals if e["new_official_twi"])
    n_note = sum(1 for e in proposals if e["note"])
    print(
        f"\nProposal -> {args.out}: rows={len(proposals)} bgm_id={n_bid} new_chi={n_chi} "
        f"new_ep={n_ep} new_tb_date={n_tb} site={n_site} twi={n_twi} need_review={n_note} no_match={len(no_match)}"
    )
    if no_match:
        print("\n无匹配行:")
        for e in no_match:
            print(f"  {e['old_time_begin']} {e['atype']} | {e['db_title']}")
    if n_note:
        print("\n需人工复核（有 note）:")
        for e in proposals:
            if e["note"]:
                print(f"  [{e['match']}] {e['db_title']} -> #{e['bgm_id']} {e['bgm_name']} | {e['note']}")


if __name__ == "__main__":
    main()
