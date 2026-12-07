#!/usr/bin/env python3
"""Read-only new anime discovery & proposal generator (Bangumi Archive + Syoboi Calendar).

Discovers anime scheduled in target season(s) or date range that are NOT yet in public.anime_list,
deduplicates against existing DB titles/IDs/aliases, enriches with Syoboi ProgLookup 30h premiere
times and TV slot hints, and writes a UTF-8-SIG TSV directly usable with `apply_plan.py --insert-plan`.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bgm_archive import DEFAULT_CACHE_DIR as BGM_CACHE_DIR, resolve_subject_jsonlines  # noqa: E402
from bgm_match import (  # noqa: E402
    build_subject_index,
    jp_date_to_iso,
    jp_fuzzy_placeholder,
    load_anime_subjects,
    loose_title,
    main_head_key,
    norm_title,
    parse_infobox,
    season_norm_title,
)
from db_config import connect_db  # noqa: E402
from export_schedule import month_to_season_code  # noqa: E402
from syoboi_sync import (  # noqa: E402
    DEFAULT_CACHE_DIR as SYOBOI_CACHE_DIR,
    build_title_lookup_map,
    count_episodes_from_subtitles,
    fetch_episode1_programs,
    fetch_title_details,
    infer_broadcast_hints,
    pick_fastest_premiere,
    sync_channels,
    sync_title_index,
)

ATYPE_BY_BGM_PLATFORM = {1: "TVA", 2: "OVA", 3: "MOV", 5: "WEB"}
KANA_RE = re.compile(r"[ぁ-んァ-ヴー]")
CN_ORIGIN_RE = re.compile(
    r"中国|bilibili|哔哩哔哩|腾讯视频|爱奇艺|优酷|芒果TV|玄机科技|绘梦|若森数字|彩条屋|追光动画|上海美术电影|国产动画|国漫",
    re.I,
)
JP_ORIGIN_RE = re.compile(
    r"\.jp\b|TOKYO MX|テレビ東京|フジテレビ|日本テレビ|TBS|MBS|NHK|AT-X|BS11|アニプレックス|KADOKAWA|東映|サンライズ|ボンズ|MAPPA|ufotable|京都アニメーション|シャフト|A-1 Pictures|CloverWorks|WIT STUDIO|Production I\.G|集英社|講談社|小学館|秋田書店|白泉社|芳文社",
    re.I,
)
NON_JP_META_TAGS = {
    "中国", "国产", "欧美", "美国", "法国", "韩国", "英国", "加拿大",
    "德国", "俄罗斯", "意大利", "西班牙", "台湾", "香港", "比利时", "澳大利亚",
}
ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

INSERT_PROPOSAL_FIELDS = [
    "title",
    "title_chi",
    "atype",
    "time_begin",
    "episode",
    "official_site",
    "official_twi",
    "broadcast_slot",
    "stream_platform",
    "cour_type",
    "release_mode",
    "broadcast_note",
    "bgm_id",
    "syoboi_tid",
    "sources",
    "possible_dup",
    "note",
]


def season_to_date_bounds(season_code: str) -> tuple[str, str]:
    """Convert YYYY-01/04/07/10 to [start_inclusive, end_exclusive) matching export_schedule."""
    year_s, mo_s = season_code.split("-")
    year, mo = int(year_s), int(mo_s)
    if mo == 1:
        return f"{year - 1:04d}-12-01", f"{year:04d}-03-01"
    if mo == 4:
        return f"{year:04d}-03-01", f"{year:04d}-06-01"
    if mo == 7:
        return f"{year:04d}-06-01", f"{year:04d}-09-01"
    if mo == 10:
        return f"{year:04d}-09-01", f"{year:04d}-12-01"
    raise ValueError(f"Unsupported season code {season_code!r}; expected YYYY-01/04/07/10")


def is_likely_japanese_anime(subject: dict[str, Any]) -> bool:
    """Filter out obvious non-Japanese donghua / Western cartoons from Bangumi Archive."""
    meta_tags = set(subject.get("meta_tags") or [])
    if "日本" in meta_tags:
        return True
    if meta_tags & NON_JP_META_TAGS:
        return False
    name = subject.get("name") or ""
    name_cn = subject.get("name_cn") or ""
    infobox = subject.get("infobox") or ""
    if KANA_RE.search(name):
        return True
    if JP_ORIGIN_RE.search(infobox):
        return True
    if CN_ORIGIN_RE.search(infobox):
        return False
    # Pure Hanzi title identical to name_cn (or without name_cn/kana) is almost always donghua
    if name and re.search(r"[一-龯]", name) and not KANA_RE.search(name):
        if name == name_cn or not name_cn:
            return False
    # English/Western titles without any Japanese markers
    if re.fullmatch(r"[A-Za-z0-9\s:!?.,'\"&\-+/()àéèêëîïôùûçÀÉÈÊËÎÏÔÙÛÇ]+", name):
        if not re.search(
            r"日本|Japan|監督|シリーズ構成|キャラクターデザイン|アニメーション制作", infobox
        ):
            return False
    return True


def build_db_dedup_index(db_rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    bgm_ids: set[int] = set()
    syoboi_tids: set[int] = set()
    exact_keys: dict[str, str] = {}
    head_keys: dict[str, list[str]] = {}

    for row in db_rows:
        title, title_chi, bgm_id, syoboi_tid, tb = row
        if bgm_id is not None:
            bgm_ids.add(int(bgm_id))
        if syoboi_tid is not None:
            syoboi_tids.add(int(syoboi_tid))
        for raw in (title, title_chi):
            if not raw:
                continue
            for k in (norm_title(raw), loose_title(raw), season_norm_title(raw)):
                if k:
                    exact_keys.setdefault(k, title)
        hk = main_head_key(title)
        if hk:
            head_keys.setdefault(hk, []).append(f"{title} ({tb or '?'})")

    return {
        "bgm_ids": bgm_ids,
        "syoboi_tids": syoboi_tids,
        "exact_keys": exact_keys,
        "head_keys": head_keys,
    }


def check_db_duplicate(
    *,
    title: str,
    aliases: list[str],
    bgm_id: int | None,
    syoboi_tid: int | None,
    dedup_idx: dict[str, Any],
) -> tuple[bool, str]:
    """Return (is_exact_dup, possible_dup_warning)."""
    if bgm_id is not None and bgm_id in dedup_idx["bgm_ids"]:
        return True, f"bgm_id:{bgm_id}"
    if syoboi_tid is not None and syoboi_tid in dedup_idx["syoboi_tids"]:
        return True, f"syoboi_tid:{syoboi_tid}"
    for cand in [title, *aliases]:
        if not cand:
            continue
        for k in (norm_title(cand), loose_title(cand), season_norm_title(cand)):
            if k and k in dedup_idx["exact_keys"]:
                return True, f"title:{dedup_idx['exact_keys'][k]}"
    hk = main_head_key(title)
    if hk and hk in dedup_idx["head_keys"]:
        return False, " | ".join(dedup_idx["head_keys"][hk][:3])
    return False, ""


def subject_in_window(subject: dict[str, Any], info: dict[str, Any], time1: str, time2: str) -> str:
    """Return normalized date/placeholder if subject falls in [time1, time2), else ''."""
    iso = jp_date_to_iso(info["onair"]) or jp_date_to_iso(info["premiere"]) or (subject.get("date") or "")
    if iso and ISO_DATE_RE.match(iso):
        return iso if (time1 <= iso < time2) else ""
    ph = jp_fuzzy_placeholder(info["onair"] or info["premiere"], current_year=None)
    if ph:
        # Compare YYYY-MM-01 against window so '2027-04-31' matches [2027-03-01, 2027-06-01)
        ym_start = ph[:7] + "-01"
        return ph if (time1 <= ym_start < time2) else ""
    return ""


def discover_missing_entries(
    *,
    db_rows: list[tuple[Any, ...]],
    subjects: list[dict[str, Any]],
    time1: str,
    time2: str,
    syoboi_details: dict[int, dict[str, str]] | None = None,
    syoboi_progs: dict[int, list[dict[str, str]]] | None = None,
    syoboi_channels: dict[str, str] | None = None,
    syoboi_index: dict[str, dict[str, str]] | None = None,
    include_all_regions: bool = False,
    include_nsfw: bool = False,
    allowed_atypes: set[str] | None = None,
) -> list[dict[str, str]]:
    dedup_idx = build_db_dedup_index(db_rows)
    sy_exact, sy_season = build_title_lookup_map(syoboi_index or {})
    bgm_primary, bgm_alias, _, _ = build_subject_index(subjects)

    syoboi_details = syoboi_details or {}
    syoboi_progs = syoboi_progs or {}
    syoboi_channels = syoboi_channels or {}

    proposals: list[dict[str, str]] = []
    seen_bgm_ids: set[int] = set()
    seen_syoboi_tids: set[int] = set()

    # 1) Discover from Bangumi Archive
    for s in subjects:
        atype = ATYPE_BY_BGM_PLATFORM.get(s.get("platform"))
        if not atype:
            continue
        if allowed_atypes and atype not in allowed_atypes:
            continue
        info = parse_infobox(s.get("infobox") or "")
        date_hit = subject_in_window(s, info, time1, time2)
        if not date_hit:
            continue
        if not include_nsfw and (s.get("nsfw") or "R18" in (s.get("meta_tags") or [])):
            continue
        if not include_all_regions and not is_likely_japanese_anime(s):
            continue

        title = (s.get("name") or "").strip()
        if not title:
            continue
        bgm_id = int(s["id"])

        # Cross-match Syoboi TID if available
        sy_tid: int | None = None
        for k in (norm_title(title), loose_title(title)):
            if k and k in sy_exact:
                sy_tid = max(sy_exact[k], key=lambda x: x[0])[0]
                break
        if sy_tid is None:
            sk = season_norm_title(title)
            if sk and sk in sy_season:
                sy_tid = max(sy_season[sk], key=lambda x: x[0])[0]

        is_dup, possible_dup = check_db_duplicate(
            title=title,
            aliases=[s.get("name_cn") or "", *info["aliases"]],
            bgm_id=bgm_id,
            syoboi_tid=sy_tid,
            dedup_idx=dedup_idx,
        )
        if is_dup:
            continue

        seen_bgm_ids.add(bgm_id)
        if sy_tid is not None:
            seen_syoboi_tids.add(sy_tid)

        tb = date_hit
        slot = ""
        platform = ""
        cour = ""
        release = ""
        ep = s.get("eps") if atype not in ("MOV", "OVA") else None
        sources = ["bangumi"]
        notes: list[str] = []

        if sy_tid is not None:
            sources.append("syoboi")
            det = syoboi_details.get(sy_tid)
            if det:
                hints = infer_broadcast_hints(det.get("Comment"), det.get("FirstCh"), None, title=title)
                slot = hints["slot_hint"]
                if atype == "WEB" or hints["release_hint"] == "binge":
                    platform = hints["platform_hint"]
                if hints["cour_hint"] and not hints["cour_hint"].endswith("?"):
                    cour = hints["cour_hint"]
                release = hints["release_hint"]
                if ep is None and atype not in ("MOV", "OVA"):
                    ep = count_episodes_from_subtitles(det.get("SubTitles"))
            prog_30h, prog_ch, prog_extra = pick_fastest_premiere(
                syoboi_progs.get(sy_tid, []), syoboi_channels
            )
            if prog_30h:
                tb = prog_30h
                if prog_ch:
                    notes.append(f"最速:{prog_ch}")
            if prog_extra:
                notes.append(prog_extra)

        if possible_dup:
            notes.append(f"疑似与库内已有相近:{possible_dup}")

        proposals.append(
            {
                "title": title,
                "title_chi": (s.get("name_cn") or "").strip() if (s.get("name_cn") or "").strip() != title else "",
                "atype": atype,
                "time_begin": tb,
                "episode": "" if ep is None else str(ep),
                "official_site": info["site"],
                "official_twi": info["x"],
                "broadcast_slot": slot,
                "stream_platform": platform,
                "cour_type": cour,
                "release_mode": release,
                "broadcast_note": "",
                "bgm_id": str(bgm_id),
                "syoboi_tid": "" if sy_tid is None else str(sy_tid),
                "sources": "+".join(sources),
                "possible_dup": possible_dup,
                "note": "; ".join(notes),
            }
        )

    # 2) Discover Syoboi-only entries not already covered by Bangumi
    for tid, det in sorted(syoboi_details.items()):
        if tid in seen_syoboi_tids:
            continue
        cat = (det.get("Cat") or "").strip()
        if cat not in ("1", "7", "10"):  # 1=TV anime, 7=OVA, 10=anime-related
            continue
        fy, fm = det.get("FirstYear") or "", det.get("FirstMonth") or ""
        if not (fy.isdigit() and fm.isdigit()):
            continue
        ym_start = f"{int(fy):04d}-{int(fm):02d}-01"
        if not (time1 <= ym_start < time2):
            continue

        title = (det.get("Title") or "").strip()
        if not title:
            continue
        atype = "OVA" if cat == "7" else "TVA"
        if allowed_atypes and atype not in allowed_atypes:
            continue

        # Cross-check Bangumi by title in case Bangumi had empty date
        matched_bgm: dict[str, Any] | None = None
        for k in (norm_title(title), loose_title(title), season_norm_title(title)):
            if k and k in bgm_primary:
                matched_bgm = bgm_primary[k][0]
                break
            if k and k in bgm_alias:
                matched_bgm = bgm_alias[k][0]
                break
        bgm_id = int(matched_bgm["id"]) if matched_bgm else None
        if bgm_id is not None and bgm_id in seen_bgm_ids:
            continue

        is_dup, possible_dup = check_db_duplicate(
            title=title,
            aliases=[matched_bgm.get("name_cn") or ""] if matched_bgm else [],
            bgm_id=bgm_id,
            syoboi_tid=tid,
            dedup_idx=dedup_idx,
        )
        if is_dup:
            continue

        prog_30h, prog_ch, prog_extra = pick_fastest_premiere(
            syoboi_progs.get(tid, []), syoboi_channels
        )
        tb = prog_30h or f"{int(fy):04d}-{int(fm):02d}-31"
        hints = infer_broadcast_hints(det.get("Comment"), det.get("FirstCh"), None, title=title)
        info = parse_infobox(matched_bgm.get("infobox") or "") if matched_bgm else {"site": "", "x": ""}
        ep = count_episodes_from_subtitles(det.get("SubTitles"))
        if ep is None and matched_bgm:
            ep = matched_bgm.get("eps")

        notes = []
        if prog_ch:
            notes.append(f"最速:{prog_ch}")
        if prog_extra:
            notes.append(prog_extra)
        if possible_dup:
            notes.append(f"疑似与库内已有相近:{possible_dup}")

        proposals.append(
            {
                "title": title,
                "title_chi": (matched_bgm.get("name_cn") or "").strip() if matched_bgm and (matched_bgm.get("name_cn") or "").strip() != title else "",
                "atype": atype,
                "time_begin": tb,
                "episode": "" if (ep is None or atype in ("MOV", "OVA")) else str(ep),
                "official_site": info["site"],
                "official_twi": info["x"],
                "broadcast_slot": hints["slot_hint"],
                "stream_platform": hints["platform_hint"] if hints["release_hint"] == "binge" else "",
                "cour_type": hints["cour_hint"] if (hints["cour_hint"] and not hints["cour_hint"].endswith("?")) else "",
                "release_mode": hints["release_hint"],
                "broadcast_note": "",
                "bgm_id": "" if bgm_id is None else str(bgm_id),
                "syoboi_tid": str(tid),
                "sources": "syoboi+bangumi" if matched_bgm else "syoboi",
                "possible_dup": possible_dup,
                "note": "; ".join(notes),
            }
        )

    proposals.sort(key=lambda r: (r["time_begin"], r["atype"], r["title"]))
    return proposals


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover new anime missing from public.anime_list.")
    parser.add_argument("--seasons", nargs="*", default=[], help="Target season codes, e.g. 2027-01 2027-04")
    parser.add_argument("--time1", type=str, default="", help="Start date inclusive (YYYY-MM-DD)")
    parser.add_argument("--time2", type=str, default="", help="End date exclusive (YYYY-MM-DD)")
    parser.add_argument("--atypes", nargs="*", default=[], help="Optional atype filter, e.g. TVA WEB")
    parser.add_argument("--dump", type=Path, default=None, help="Local Bangumi dump dir or subject.jsonlines")
    parser.add_argument("--bgm-cache", type=Path, default=BGM_CACHE_DIR)
    parser.add_argument("--syoboi-cache", type=Path, default=SYOBOI_CACHE_DIR)
    parser.add_argument("--env", type=Path, default=Path("env.txt"))
    parser.add_argument("--out", type=Path, default=Path("work/new_entries_proposal.tsv"))
    parser.add_argument("--refresh", action="store_true", help="Force refresh Bangumi Archive")
    parser.add_argument("--offline-syoboi", action="store_true", help="Use cached Syoboi index without API calls")
    parser.add_argument("--no-prog-lookup", action="store_true", help="Skip Syoboi ProgLookup 30h fetch")
    parser.add_argument("--recent-tids", type=int, default=250, help="Inspect top N newest Syoboi TIDs for Syoboi-only discovery")
    parser.add_argument("--include-all-regions", action="store_true", help="Do not filter out non-Japanese donghua/cartoons")
    parser.add_argument("--include-nsfw", action="store_true", help="Do not filter out R18/NSFW Bangumi entries")
    args = parser.parse_args()

    if args.seasons:
        bounds = [season_to_date_bounds(s) for s in args.seasons]
        time1 = min(b[0] for b in bounds)
        time2 = max(b[1] for b in bounds)
    elif args.time1 and args.time2:
        time1, time2 = args.time1, args.time2
    else:
        raise SystemExit("Provide either --seasons (e.g. 2027-01 2027-04) or --time1 and --time2.")

    subject_file = resolve_subject_jsonlines(
        dump_path=args.dump, cache_dir=args.bgm_cache, refresh=args.refresh
    )
    subjects, n_lines = load_anime_subjects(subject_file)
    print(f"Loaded Bangumi Archive: {len(subjects)} anime subjects (from {n_lines} lines)")

    with connect_db(args.env, read_only=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT title, title_chi, bgm_id, syoboi_tid, time_begin FROM anime_list")
            db_rows = cur.fetchall()
    print(f"Loaded DB dedup index: {len(db_rows)} existing rows")

    syoboi_index: dict[str, dict[str, str]] = {}
    syoboi_details: dict[int, dict[str, str]] = {}
    syoboi_progs: dict[int, list[dict[str, str]]] = {}
    syoboi_channels: dict[str, str] = {}

    index_path = args.syoboi_cache / "titles_index.json"
    if args.offline_syoboi:
        if index_path.exists():
            syoboi_index = json.loads(index_path.read_text(encoding="utf-8")).get("titles") or {}
        ch_path = args.syoboi_cache / "channels.json"
        if ch_path.exists():
            syoboi_channels = json.loads(ch_path.read_text(encoding="utf-8"))
        det_cache_path = args.syoboi_cache / "details_cache.json"
        if det_cache_path.exists():
            raw_det = json.loads(det_cache_path.read_text(encoding="utf-8"))
            syoboi_details = {int(k): v for k, v in raw_det.items()}
    else:
        syoboi_index = sync_title_index(args.syoboi_cache)
        syoboi_channels = sync_channels(args.syoboi_cache)
        # Fetch details for top recent TIDs (covers upcoming seasons cleanly in <=4 polite batches)
        top_tids = sorted((int(k) for k in syoboi_index.keys()), reverse=True)[: args.recent_tids]
        syoboi_details = fetch_title_details(top_tids) if top_tids else {}
        if not args.no_prog_lookup and syoboi_details:
            # Only fetch ProgLookup for TIDs whose FirstYear/FirstMonth falls in [time1, time2)
            window_tids: list[int] = []
            for tid, det in syoboi_details.items():
                fy, fm = det.get("FirstYear") or "", det.get("FirstMonth") or ""
                if fy.isdigit() and fm.isdigit():
                    ym_start = f"{int(fy):04d}-{int(fm):02d}-01"
                    if time1 <= ym_start < time2:
                        window_tids.append(tid)
            if window_tids:
                syoboi_progs = fetch_episode1_programs(window_tids)

    allowed_atypes = {a.upper() for a in args.atypes} if args.atypes else None
    proposals = discover_missing_entries(
        db_rows=db_rows,
        subjects=subjects,
        time1=time1,
        time2=time2,
        syoboi_details=syoboi_details,
        syoboi_progs=syoboi_progs,
        syoboi_channels=syoboi_channels,
        syoboi_index=syoboi_index,
        include_all_regions=args.include_all_regions,
        include_nsfw=args.include_nsfw,
        allowed_atypes=allowed_atypes,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=INSERT_PROPOSAL_FIELDS, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        w.writerows(proposals)

    by_season: dict[str, int] = {}
    for p in proposals:
        tb = p["time_begin"]
        if len(tb) >= 7 and tb[:4].isdigit() and tb[5:7].isdigit():
            sc = month_to_season_code(int(tb[:4]), int(tb[5:7]))
        else:
            sc = "other"
        by_season[sc] = by_season.get(sc, 0) + 1
    n_dup_warn = sum(1 for p in proposals if p["possible_dup"])
    print(
        f"Discovered {len(proposals)} candidate new entries in [{time1}, {time2}) "
        f"(by_season={by_season}, possible_dup_warnings={n_dup_warn}) -> {args.out}"
    )


if __name__ == "__main__":
    main()
