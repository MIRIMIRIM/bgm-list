#!/usr/bin/env python3
"""Read-only Syoboi Calendar (cal.syoboi.jp/db.php) cache & proposal generator.

Uses the official public XML API (db.php):
- Caches TID <-> Title index in .cache/syoboi/titles_index.json with LastUpdate incremental sync.
- Fetches TitleLookup details in polite batches of <=100 TIDs.
- Extracts episode counts (from SubTitles), cour span (FirstMonth..FirstEndMonth),
  first broadcast channel/platform, TV slot hints, and binge-release hints from Comment.
- Outputs a UTF-8-SIG proposal TSV for human review before apply_plan.py.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bgm_match import (  # noqa: E402
    build_tba_sql_clause,
    classify_db_time_begin,
    loose_title,
    norm_title,
    season_norm_title,
)
from db_config import connect_db  # noqa: E402

SYOBOI_DB_URL = "https://cal.syoboi.jp/db.php"
DEFAULT_CACHE_DIR = Path(".cache/syoboi")
USER_AGENT = "bgm-list-syoboi-sync/1.0 (+https://github.com/MIRIMIRIM/bgm-list)"

SUBTITLE_LINE_RE = re.compile(r"^\*(\d+)\*")
PROG_STTIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})$")
PROG_SKIP_COMMENT_RE = re.compile(r"再放送|リピート|先行上映|舞台挨拶|振り返り")

KNOWN_TV_SLOTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ノイタミナ|noitaminA", re.I), "ノイタミナ"),
    (re.compile(r"\+Ultra|プラスウルトラ", re.I), "+Ultra"),
    (re.compile(r"スーパーアニメイズム\s*TURBO", re.I), "スーパーアニメイズムTURBO"),
    (re.compile(r"スーパーアニメイズム", re.I), "スーパーアニメイズム"),
    (re.compile(r"アニメイズム", re.I), "アニメイズム"),
    (re.compile(r"NUMAnimation", re.I), "NUMAnimation"),
    (re.compile(r"IMAnimation", re.I), "IMAnimation"),
    (re.compile(r"FRIDAY ANIME NIGHT|フラアニ", re.I), "フラアニ"),
    (re.compile(r"ANiMAZiNG!!!", re.I), "ANiMAZiNG!!!"),
    (re.compile(r"アガルアニメ", re.I), "アガルアニメ"),
    (re.compile(r"「日5」|日5枠|にちご", re.I), "日5"),
]

KNOWN_PLATFORMS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bNetflix\b|ネットフリックス", re.I), "Netflix"),
    (re.compile(r"Disney\+|ディズニープラス", re.I), "Disney+"),
    (re.compile(r"Amazon\s*Prime|Prime\s*Video|プライム・?ビデオ", re.I), "Prime Video"),
    (re.compile(r"\bABEMA\b", re.I), "ABEMA"),
    (re.compile(r"\bYouTube\b", re.I), "YouTube"),
    (re.compile(r"dアニメストア", re.I), "dアニメストア"),
]

PROPOSAL_FIELDS = [
    "db_title",
    "old_time_begin",
    "atype",
    "match",
    "new_syoboi_tid",
    "syoboi_title",
    "syoboi_span",
    "syoboi_first_ch",
    "prog_first_30h",
    "prog_first_ch",
    "new_time_begin",
    "db_episode",
    "new_episode",
    "cour_hint",
    "release_hint",
    "slot_hint",
    "platform_hint",
    "note",
]


def fetch_syoboi_xml(params: dict[str, str], *, timeout: int = 30) -> ET.Element:
    query = urllib.parse.urlencode(params)
    url = f"{SYOBOI_DB_URL}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    root = ET.fromstring(raw)
    code_el = root.find("./Result/Code")
    if code_el is not None and (code_el.text or "").strip() not in ("200", "404"):
        msg_el = root.find("./Result/Message")
        raise RuntimeError(
            f"Syoboi API error code={code_el.text}: {msg_el.text if msg_el is not None else ''}"
        )
    return root


def parse_title_items(root: ET.Element) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for el in root.findall("./TitleItems/TitleItem"):
        rec: dict[str, str] = {}
        for child in el:
            rec[child.tag] = (child.text or "").strip()
        if rec.get("TID"):
            items.append(rec)
    return items


def parse_prog_items(root: ET.Element) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for el in root.findall("./ProgItems/ProgItem"):
        rec: dict[str, str] = {}
        for child in el:
            rec[child.tag] = (child.text or "").strip()
        if rec.get("TID") and rec.get("StTime"):
            items.append(rec)
    return items


def to_30h_jst(st_time: str) -> str:
    """Convert 24h JST 'YYYY-MM-DD HH:MM:SS' to anime 30h format (00:00-05:59 -> prev day 24:00-29:59)."""
    m = PROG_STTIME_RE.match((st_time or "").strip())
    if not m:
        return ""
    year, month, day, hour, minute, sec = map(int, m.groups())
    base = dt.date(year, month, day)
    if hour < 6:
        base = base - dt.timedelta(days=1)
        hour += 24
    return f"{base.isoformat()} {hour:02d}:{minute:02d}:{sec:02d}"


def pick_fastest_premiere(
    progs: list[dict[str, str]],
    channels: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Select the earliest non-deleted, non-rerun Episode 1 broadcast in 30h JST format.

    Returns (time_30h, channel_name, note).
    """
    valid: list[tuple[str, int, dict[str, str]]] = []
    for p in progs:
        if p.get("Deleted") == "1":
            continue
        if (p.get("Count") or "1") != "1":
            continue
        try:
            flag = int(p.get("Flag") or "0")
        except ValueError:
            flag = 0
        if flag & 8:  # 再 (rerun)
            continue
        comment = p.get("ProgComment") or ""
        if PROG_SKIP_COMMENT_RE.search(comment):
            continue
        st = (p.get("StTime") or "").strip()
        if not PROG_STTIME_RE.match(st):
            continue
        # Prefer Flag&2 (新) slightly when exact same StTime
        is_new_rank = 0 if (flag & 2) else 1
        valid.append((st, is_new_rank, p))

    if not valid:
        return "", "", ""

    valid.sort(key=lambda x: (x[0], x[1], int(x[2].get("ChID") or "99999")))
    earliest_st, _, best = valid[0]
    time_30h = to_30h_jst(earliest_st)
    ch_id = best.get("ChID") or ""
    ch_name = (channels or {}).get(ch_id) or (f"ChID:{ch_id}" if ch_id else "")
    extra = ""
    if best.get("ProgComment"):
        extra = f"prog_comment={best['ProgComment']}"
    return time_30h, ch_name, extra


def sync_channels(cache_dir: Path, *, refresh_full: bool = False) -> dict[str, str]:
    """Load or fetch Syoboi ChID -> ChName map cached in .cache/syoboi/channels.json."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    ch_path = cache_dir / "channels.json"
    if ch_path.exists() and not refresh_full:
        return json.loads(ch_path.read_text(encoding="utf-8"))

    root = fetch_syoboi_xml({"Command": "ChLookup"})
    channels: dict[str, str] = {}
    for el in root.findall("./ChItems/ChItem"):
        cid = (el.findtext("ChID") or "").strip()
        cname = (el.findtext("ChName") or "").strip()
        if cid and cname:
            channels[cid] = cname
    ch_path.write_text(json.dumps(channels, ensure_ascii=False, indent=1), encoding="utf-8")
    return channels


def fetch_episode1_programs(
    tids: list[int],
    *,
    batch_size: int = 50,
    delay_sec: float = 0.5,
) -> dict[int, list[dict[str, str]]]:
    """Fetch Episode 1 (Count=1) broadcast programs via Syoboi ProgLookup."""
    by_tid: dict[int, list[dict[str, str]]] = {}
    unique_tids = sorted(set(tids))
    for i in range(0, len(unique_tids), batch_size):
        chunk = unique_tids[i : i + batch_size]
        root = fetch_syoboi_xml(
            {
                "Command": "ProgLookup",
                "TID": ",".join(str(t) for t in chunk),
                "Count": "1",
            }
        )
        for item in parse_prog_items(root):
            by_tid.setdefault(int(item["TID"]), []).append(item)
        if i + batch_size < len(unique_tids) and delay_sec > 0:
            time.sleep(delay_sec)
    return by_tid


def count_episodes_from_subtitles(subtitles_text: str | None) -> int | None:
    """Count distinct positive numbered episodes in this TID's SubTitles (*01*title...).

    Uses count of distinct episode numbers rather than max(ep), because sequel TIDs on
    Syoboi often continue cumulative numbering from Season 1 (e.g. *171*..*180* = 10 eps).
    """
    if not subtitles_text:
        return None
    nums: set[int] = set()
    for line in subtitles_text.splitlines():
        m = SUBTITLE_LINE_RE.match(line.strip())
        if m:
            ep = int(m.group(1))
            if ep > 0:
                nums.add(ep)
    return len(nums) if nums else None


def compute_span_months(
    first_year: str, first_month: str, end_year: str, end_month: str
) -> int | None:
    try:
        fy, fm = int(first_year), int(first_month)
        ey, em = int(end_year), int(end_month)
    except (TypeError, ValueError):
        return None
    if not (1950 <= fy <= 2100 and 1 <= fm <= 12 and 1950 <= ey <= 2100 and 1 <= em <= 12):
        return None
    span = (ey - fy) * 12 + (em - fm) + 1
    return span if span > 0 else None


def infer_broadcast_hints(
    comment: str | None,
    first_ch: str | None,
    span_months: int | None,
    title: str = "",
) -> dict[str, str]:
    """Extract conservative hints for cour_type, release_mode, broadcast_slot, stream_platform."""
    text = f"{comment or ''}\n{first_ch or ''}"
    cour_hint = ""
    if re.search(r"分割\s*2\s*クール|分割2クール", text):
        cour_hint = "split_2cour_2" if re.search(r"第2クール|2nd\s*cour|part\s*2", title, re.I) else "split_2cour_1"
    elif re.search(r"連続\s*2\s*クール|連続2クール", text):
        cour_hint = "2cour"
    elif re.search(r"分割\s*3\s*クール", text):
        cour_hint = "split_3cour_1"
    elif span_months is not None:
        if 5 <= span_months <= 7:
            cour_hint = "2cour?"
        elif 8 <= span_months <= 10:
            cour_hint = "3cour?"
        elif 11 <= span_months <= 14:
            cour_hint = "4cour?"

    release_hint = ""
    for line in text.splitlines():
        if re.search(r"振り返り|再放送|リピート|特番", line):
            continue
        if re.search(r"全\d+話.*(?:一挙|同時|イッキ見)|一挙配信|イッキ見", line):
            release_hint = "binge"
            break

    slot_hint = ""
    for pat, label in KNOWN_TV_SLOTS:
        if pat.search(text):
            slot_hint = label
            break

    platform_hint = ""
    for pat, label in KNOWN_PLATFORMS:
        if pat.search(first_ch or ""):
            platform_hint = label
            break
    if not platform_hint and comment:
        # Only pull from Comment when exclusive / fastest / binge streaming is mentioned
        for line in comment.splitlines():
            if re.search(r"独占|最速|一挙|イッキ見|Netflix|Disney\+", line, re.I):
                for pat, label in KNOWN_PLATFORMS:
                    if pat.search(line):
                        platform_hint = label
                        break
                if platform_hint:
                    break

    return {
        "cour_hint": cour_hint,
        "release_hint": release_hint,
        "slot_hint": slot_hint,
        "platform_hint": platform_hint,
    }


def sync_title_index(cache_dir: Path, *, refresh_full: bool = False) -> dict[str, dict[str, str]]:
    """Load or incrementally update .cache/syoboi/titles_index.json."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    index_path = cache_dir / "titles_index.json"
    titles: dict[str, dict[str, str]] = {}
    last_update = ""

    if index_path.exists() and not refresh_full:
        saved = json.loads(index_path.read_text(encoding="utf-8"))
        titles = saved.get("titles") or {}
        last_update = saved.get("last_update") or ""

    params = {
        "Command": "TitleLookup",
        "TID": "*",
        "Fields": "TID,Title,LastUpdate",
    }
    if last_update and not refresh_full:
        params["LastUpdate"] = f"{last_update}-"

    root = fetch_syoboi_xml(params)
    fetched = parse_title_items(root)
    max_lu = last_update
    for item in fetched:
        tid = item["TID"]
        lu = item.get("LastUpdate") or ""
        titles[tid] = {"title": item.get("Title") or "", "last_update": lu}
        # Convert "YYYY-MM-DD HH:MM:SS" -> "YYYYMMDD_HHMMSS" for Syoboi LastUpdate param
        lu_compact = re.sub(r"[-:]", "", lu).replace(" ", "_")
        if lu_compact > max_lu:
            max_lu = lu_compact

    if not max_lu:
        max_lu = dt.datetime.now(tz=dt.timezone(dt.timedelta(hours=9))).strftime("%Y%m%d_%H%M%S")

    index_path.write_text(
        json.dumps({"last_update": max_lu, "titles": titles}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"Syoboi title index ready: {len(titles)} total ({len(fetched)} fetched, last_update={max_lu})")
    return titles


def build_title_lookup_map(
    titles_index: dict[str, dict[str, str]],
) -> tuple[dict[str, list[tuple[int, str]]], dict[str, list[tuple[int, str]]]]:
    exact_map: dict[str, list[tuple[int, str]]] = {}
    season_map: dict[str, list[tuple[int, str]]] = {}
    for tid_str, rec in titles_index.items():
        tid = int(tid_str)
        t = rec.get("title") or ""
        for k in {norm_title(t), loose_title(t)}:
            if k:
                exact_map.setdefault(k, []).append((tid, t))
        sk = season_norm_title(t)
        if sk:
            season_map.setdefault(sk, []).append((tid, t))
    return exact_map, season_map


def match_db_title(
    db_title: str,
    existing_tid: int | None,
    titles_index: dict[str, dict[str, str]],
    exact_map: dict[str, list[tuple[int, str]]],
    season_map: dict[str, list[tuple[int, str]]],
) -> tuple[int | None, str]:
    if existing_tid is not None and str(existing_tid) in titles_index:
        return existing_tid, "stored-tid"

    for key in (norm_title(db_title), loose_title(db_title)):
        hits = exact_map.get(key)
        if hits:
            # Prefer highest TID (newest entry) when multiple remakes share exact name
            tid, _ = max(hits, key=lambda x: x[0])
            return tid, "exact"

    sk = season_norm_title(db_title)
    hits = season_map.get(sk)
    if hits:
        tid, _ = max(hits, key=lambda x: x[0])
        return tid, "season-norm"

    return None, "NONE"


def fetch_title_details(tids: list[int], *, batch_size: int = 80, delay_sec: float = 0.6) -> dict[int, dict[str, str]]:
    details: dict[int, dict[str, str]] = {}
    unique_tids = sorted(set(tids))
    for i in range(0, len(unique_tids), batch_size):
        chunk = unique_tids[i : i + batch_size]
        root = fetch_syoboi_xml(
            {
                "Command": "TitleLookup",
                "TID": ",".join(str(t) for t in chunk),
                "Fields": "TID,Title,FirstYear,FirstMonth,FirstEndYear,FirstEndMonth,FirstCh,SubTitles,Comment,Cat",
            }
        )
        for item in parse_title_items(root):
            details[int(item["TID"])] = item
        if i + batch_size < len(unique_tids) and delay_sec > 0:
            time.sleep(delay_sec)
    return details


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Syoboi Calendar (db.php) proposal generator.")
    parser.add_argument("--env", type=Path, default=Path("env.txt"))
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--out", type=Path, default=Path("work/syoboi_proposal.tsv"))
    parser.add_argument("--prefix", type=str, default="", help="Filter DB time_begin prefix (e.g. 2027-01 or 2026-)")
    parser.add_argument("--time1", type=str, default="", help="Start date inclusive (YYYY-MM-DD)")
    parser.add_argument("--time2", type=str, default="", help="End date exclusive (YYYY-MM-DD)")
    parser.add_argument(
        "--include-tba",
        action="store_true",
        help="Also include TBA/year-placeholder rows (2099-%% or YYYY-12-31) when filtering by range",
    )
    parser.add_argument(
        "--no-prog-lookup",
        action="store_true",
        help="Skip ProgLookup Episode 1 fastest 30h broadcast time extraction",
    )
    parser.add_argument("--refresh-full", action="store_true", help="Force full TID=* title index refresh")
    parser.add_argument("--offline-index", action="store_true", help="Use cached titles_index.json without syncing")
    args = parser.parse_args()

    if args.offline_index:
        index_path = args.cache_dir / "titles_index.json"
        titles_index = json.loads(index_path.read_text(encoding="utf-8")).get("titles") or {}
    else:
        titles_index = sync_title_index(args.cache_dir, refresh_full=args.refresh_full)

    channels: dict[str, str] = {}
    if not args.no_prog_lookup:
        ch_path = args.cache_dir / "channels.json"
        if args.offline_index and ch_path.exists():
            channels = json.loads(ch_path.read_text(encoding="utf-8"))
        elif not args.offline_index:
            channels = sync_channels(args.cache_dir, refresh_full=args.refresh_full)

    exact_map, season_map = build_title_lookup_map(titles_index)

    with connect_db(args.env, read_only=True) as conn:
        with conn.cursor() as cur:
            tba_or = f" OR {build_tba_sql_clause()}" if args.include_tba else ""
            if args.time1 and args.time2:
                cur.execute(
                    f"""
                    SELECT title, time_begin, atype, episode, syoboi_tid
                    FROM anime_list
                    WHERE ((time_begin >= %s AND time_begin < %s){tba_or})
                      AND coalesce(atype, '') NOT IN ('MOV', 'OVA', 'OAD')
                    ORDER BY time_begin, title
                    """,
                    (args.time1, args.time2),
                )
            elif args.prefix:
                cur.execute(
                    f"""
                    SELECT title, time_begin, atype, episode, syoboi_tid
                    FROM anime_list
                    WHERE (time_begin LIKE %s{tba_or})
                      AND coalesce(atype, '') NOT IN ('MOV', 'OVA', 'OAD')
                    ORDER BY time_begin, title
                    """,
                    (f"{args.prefix}%",),
                )
            else:
                cur.execute(
                    """
                    SELECT title, time_begin, atype, episode, syoboi_tid
                    FROM anime_list
                    WHERE coalesce(atype, '') NOT IN ('MOV', 'OVA', 'OAD')
                    ORDER BY time_begin, title
                    """
                )
            db_rows = cur.fetchall()

    matched: list[tuple[tuple[Any, ...], int | None, str]] = []
    tids_to_fetch: list[int] = []
    for row in db_rows:
        db_title, _, _, _, existing_tid = row
        tid, mtype = match_db_title(db_title, existing_tid, titles_index, exact_map, season_map)
        matched.append((row, tid, mtype))
        if tid is not None:
            tids_to_fetch.append(tid)

    details = fetch_title_details(tids_to_fetch) if tids_to_fetch else {}
    progs_by_tid = (
        fetch_episode1_programs(tids_to_fetch)
        if (tids_to_fetch and not args.no_prog_lookup)
        else {}
    )

    out_rows: list[dict[str, str]] = []
    n_prog_time = 0
    n_new_tb = 0
    for (db_title, tb, atype, db_ep, existing_tid), tid, mtype in matched:
        det = details.get(tid) if tid is not None else None
        if not det:
            out_rows.append(
                {
                    "db_title": db_title,
                    "old_time_begin": tb or "",
                    "atype": atype or "",
                    "match": mtype,
                    "db_episode": "" if db_ep is None else str(db_ep),
                    "note": "unmatched",
                }
            )
            continue

        fy, fm = det.get("FirstYear") or "", det.get("FirstMonth") or ""
        ey, em = det.get("FirstEndYear") or "", det.get("FirstEndMonth") or ""
        span = compute_span_months(fy, fm, ey, em)
        span_str = f"{fy}-{fm.zfill(2)}..{ey}-{em.zfill(2)} ({span}m)" if span else (f"{fy}-{fm.zfill(2)}" if fy and fm else "")
        ep_count = count_episodes_from_subtitles(det.get("SubTitles"))
        hints = infer_broadcast_hints(det.get("Comment"), det.get("FirstCh"), span, title=db_title)

        prog_30h, prog_ch, prog_extra = pick_fastest_premiere(progs_by_tid.get(tid, []), channels)
        if prog_30h:
            n_prog_time += 1

        tb_status, _ = classify_db_time_begin(tb)
        new_tb = ""
        notes: list[str] = []
        if prog_30h:
            if tb_status in ("date-only", "placeholder-date", "invalid-format", "invalid-date"):
                new_tb = prog_30h
                n_new_tb += 1
            elif (tb or "").strip() != prog_30h:
                notes.append(f"time_diff(db={tb},sy={prog_30h})")
        elif tb_status == "placeholder-date" and fy and fm and int(fy) < 2099:
            # Syoboi has confirmed year+month for a TBA row even before ProgLookup is populated
            notes.append(f"tba_month_hint={fy}-{fm.zfill(2)}")

        if db_ep is not None and ep_count and db_ep != ep_count:
            notes.append(f"syoboi_ep={ep_count}")
        if prog_extra:
            notes.append(prog_extra)

        out_rows.append(
            {
                "db_title": db_title,
                "old_time_begin": tb or "",
                "atype": atype or "",
                "match": mtype,
                "new_syoboi_tid": "" if existing_tid == tid else str(tid),
                "syoboi_title": det.get("Title") or "",
                "syoboi_span": span_str,
                "syoboi_first_ch": det.get("FirstCh") or "",
                "prog_first_30h": prog_30h,
                "prog_first_ch": prog_ch,
                "new_time_begin": new_tb,
                "db_episode": "" if db_ep is None else str(db_ep),
                "new_episode": str(ep_count) if (db_ep is None and ep_count is not None) else "",
                "cour_hint": hints["cour_hint"],
                "release_hint": hints["release_hint"],
                "slot_hint": hints["slot_hint"],
                "platform_hint": hints["platform_hint"],
                "note": "; ".join(notes),
            }
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PROPOSAL_FIELDS, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        for r in out_rows:
            w.writerow(r)

    n_hit = sum(1 for _, tid, _ in matched if tid is not None)
    print(
        f"Matched {n_hit}/{len(db_rows)} rows (prog_30h={n_prog_time}, new_time_begin={n_new_tb}) -> wrote {args.out}"
    )


if __name__ == "__main__":
    main()
