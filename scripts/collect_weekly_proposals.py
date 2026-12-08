#!/usr/bin/env python3
"""Stage 3: Merge pending FeedManager anime_proposals with Bangumi, Syoboi, and external findings.

- Strictly read-only against PostgreSQL (`public.anime_list` and `feed_manager.anime_proposals`).
- Merges four sources into:
  1) --update-plan-out (work/weekly_update_plan.tsv): guarded fills/time upgrades ready for apply_plan.py
  2) --insert-plan-out (work/weekly_insert_plan.tsv): conflict-free new anime insert candidates
  3) --review-out (work/weekly_review.tsv): unified review sheet (RED_CONFLICT sorted first)
  4) --report-out (work/weekly_review_report.md): Markdown summary with highlighted red conflicts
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
    build_tba_sql_clause,
    generate_proposals as generate_bgm_proposals,
    load_anime_subjects,
    loose_title,
    norm_title,
    season_norm_title,
)
from db_config import connect_db  # noqa: E402
from discover_new import (  # noqa: E402
    INSERT_PROPOSAL_FIELDS,
    build_db_dedup_index,
    check_db_duplicate,
    discover_missing_entries,
    season_to_date_bounds,
)
from export_schedule import JST, month_to_season_code  # noqa: E402
from ingest_external import (  # noqa: E402
    CONFIDENCE_RANK,
    PLAN_COLUMN_MAP,
    UPDATE_PLAN_FIELDS,
    load_findings,
    normalize_and_validate_finding,
    time_specificity,
)
from syoboi_sync import (  # noqa: E402
    DEFAULT_CACHE_DIR as SYOBOI_CACHE_DIR,
    build_title_lookup_map,
    count_episodes_from_subtitles,
    fetch_episode1_programs,
    fetch_title_details,
    infer_broadcast_hints,
    match_db_title,
    pick_fastest_premiere,
    sync_channels,
    sync_title_index,
)

WEEKLY_UPDATE_PLAN_FIELDS = [
    *UPDATE_PLAN_FIELDS,
    "proposal_ids",
    "superseded_proposal_ids",
]

WEEKLY_INSERT_PLAN_FIELDS = [
    *INSERT_PROPOSAL_FIELDS,
    "proposal_ids",
    "superseded_proposal_ids",
]

WEEKLY_REVIEW_FIELDS = [
    "severity",
    "conflict_flag",
    "kind",
    "db_title",
    "field",
    "db_value",
    "proposed_value",
    "competing_values",
    "sources",
    "confidence",
    "source_tier",
    "proposal_ids",
    "evidence_urls",
    "evidence_quotes",
    "reason",
]

SEVERITY_RANK = {"RED_CONFLICT": 0, "REVIEW": 1, "READY": 2}

ANIME_LIST_SELECT_COLS = [
    "title",
    "title_chi",
    "title_eng",
    "time_begin",
    "week",
    "atype",
    "official_site",
    "official_twi",
    "bgm_id",
    "episode",
    "cour_type::text",
    "release_mode::text",
    "broadcast_slot",
    "stream_platform",
    "broadcast_note",
    "syoboi_tid",
    "web",
    "web_note",
    "disc_release",
]


def default_target_seasons(now_jst: dt.datetime | None = None) -> list[str]:
    now = now_jst or dt.datetime.now(tz=JST)
    cur = month_to_season_code(now.year, now.month)
    y, m = (int(p) for p in cur.split("-"))
    nxt_y, nxt_m = (y + 1, 1) if m == 10 else (y, m + 3)
    return [cur, f"{nxt_y:04d}-{nxt_m:02d}"]


def fetch_live_anime_data(env_path: Path) -> tuple[dict[str, dict[str, Any]], list[tuple[Any, ...]]]:
    """Load public.anime_list once (read-only) for exact/fuzzy matching and dedup."""
    live_by_title: dict[str, dict[str, Any]] = {}
    all_rows: list[tuple[Any, ...]] = []
    col_names = [c.split("::")[0] for c in ANIME_LIST_SELECT_COLS]
    with connect_db(env_path, read_only=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(ANIME_LIST_SELECT_COLS)} FROM public.anime_list ORDER BY time_begin ASC NULLS LAST, title ASC"
            )
            for rec in cur.fetchall():
                all_rows.append(rec)
                live_by_title[rec[0]] = dict(zip(col_names, rec))
    return live_by_title, all_rows


def fetch_pending_anime_proposals(env_path: Path) -> tuple[list[dict[str, Any]], bool]:
    """Read-only fetch of feed_manager.anime_proposals WHERE status = 'pending'."""
    with connect_db(env_path, read_only=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('feed_manager.anime_proposals')")
            exists = cur.fetchone()
            if not exists or exists[0] is None:
                return [], False

            cur.execute(
                """
                SELECT id::text, source_kind, source_id::text, entry_id::text, youtube_video_id,
                       source_tier, dedup_key, action, target_title, matched_anime_title,
                       bgm_id, syoboi_tid, field_name, old_value, proposed_value,
                       payload_json, confidence, evidence_url, evidence_quote,
                       extractor_kind, extractor_model, extractor_version,
                       review_note, created_at
                FROM feed_manager.anime_proposals
                WHERE status = 'pending'
                ORDER BY source_tier ASC, created_at ASC, id ASC
                """
            )
            cols = [desc[0] for desc in cur.description]
            rows = [dict(zip(cols, rec)) for rec in cur.fetchall()]
            return rows, True


def _parse_payload_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _build_norm_title_index(live_by_title: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    idx: dict[str, list[str]] = {}
    for title in live_by_title:
        for k in {norm_title(title), loose_title(title)}:
            if k:
                idx.setdefault(k, []).append(title)
    return idx


def _resolve_db_title(
    candidate: str | None,
    live_by_title: dict[str, dict[str, Any]],
    norm_idx: dict[str, list[str]],
) -> tuple[str | None, bool]:
    """Return (matched_db_title, is_exact_match)."""
    raw = (candidate or "").strip()
    if not raw:
        return None, False
    if raw in live_by_title:
        return raw, True
    for k in (norm_title(raw), loose_title(raw)):
        hits = norm_idx.get(k) or []
        if len(hits) == 1:
            return hits[0], False
    return None, False


def _time_values_compatible(less_specific: str, more_specific: str) -> bool:
    """Return True when a placeholder/date time_begin is refined cleanly by a more specific one."""
    ls = less_specific.strip()
    ms = more_specific.strip()
    if not ls or not ms:
        return True
    if ls == ms:
        return True
    spec_l = time_specificity(ls)
    spec_m = time_specificity(ms)
    if spec_l == 0:
        return True
    if spec_l == 1:  # YYYY-12-31 -> same year
        return ls[:4] == ms[:4]
    if spec_l == 2:  # YYYY-MM-31 -> same year-month
        return ls[:7] == ms[:7]
    if spec_l == 3:  # YYYY-MM-DD -> same date (or 30h midnight hour >=24 on day before? exact date match)
        return ms.startswith(ls[:10])
    return ls == ms


def proposals_from_anime_proposals(
    raw_proposals: list[dict[str, Any]],
    live_by_title: dict[str, dict[str, Any]],
    dedup_idx: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    """Convert feed_manager.anime_proposals rows into normalized update/insert candidates + unmatched review rows."""
    norm_idx = _build_norm_title_index(live_by_title)
    update_cands: list[dict[str, Any]] = []
    insert_cands: list[dict[str, Any]] = []
    extra_review: list[dict[str, str]] = []

    for row in raw_proposals:
        pid = str(row["id"])
        action = (row.get("action") or "").strip().lower()
        target_title = (row.get("target_title") or "").strip()
        matched_title = (row.get("matched_anime_title") or "").strip() or None
        source_tier = int(row.get("source_tier") or 2)
        extractor = (row.get("extractor_kind") or row.get("source_kind") or "feed_manager").strip()
        if extractor == "rule_atx":
            source_tier = max(source_tier, 3)
        confidence = (row.get("confidence") or "medium").strip().lower()
        evidence_url = (row.get("evidence_url") or "").strip()
        evidence_quote = (row.get("evidence_quote") or "").replace("\n", " ").strip()
        payload = _parse_payload_json(row.get("payload_json"))

        if action == "update":
            resolved, is_exact = _resolve_db_title(matched_title or target_title, live_by_title, norm_idx)
            if not resolved:
                extra_review.append(
                    {
                        "severity": "REVIEW",
                        "conflict_flag": "",
                        "kind": "update",
                        "db_title": target_title,
                        "field": str(row.get("field_name") or ""),
                        "db_value": "",
                        "proposed_value": str(row.get("proposed_value") or ""),
                        "competing_values": "",
                        "sources": extractor,
                        "confidence": confidence,
                        "source_tier": str(source_tier),
                        "proposal_ids": pid,
                        "evidence_urls": evidence_url,
                        "evidence_quotes": evidence_quote,
                        "reason": "proposal_title_not_in_db",
                    }
                )
                continue

            eff_conf = confidence
            if extractor == "rule_atx" and CONFIDENCE_RANK.get(eff_conf, 0) > CONFIDENCE_RANK["medium"]:
                # AT-X schedule is accurate for AT-X only, not guaranteed fastest across Japan.
                eff_conf = "medium"
            if not is_exact and matched_title is None and CONFIDENCE_RANK.get(eff_conf, 0) > CONFIDENCE_RANK["medium"]:
                # Fuzzy/normalized-only title match never skips human verification
                eff_conf = "medium"

            clean, err = normalize_and_validate_finding(
                {
                    "db_title": resolved,
                    "field": row.get("field_name") or "",
                    "value": row.get("proposed_value") or "",
                    "confidence": eff_conf,
                    "source": extractor,
                    "evidence_url": evidence_url,
                    "evidence_quote": evidence_quote,
                }
            )
            if err or clean is None:
                extra_review.append(
                    {
                        "severity": "REVIEW",
                        "conflict_flag": "",
                        "kind": "update",
                        "db_title": resolved,
                        "field": str(row.get("field_name") or ""),
                        "db_value": "",
                        "proposed_value": str(row.get("proposed_value") or ""),
                        "competing_values": "",
                        "sources": extractor,
                        "confidence": confidence,
                        "source_tier": str(source_tier),
                        "proposal_ids": pid,
                        "evidence_urls": evidence_url,
                        "evidence_quotes": evidence_quote,
                        "reason": f"validation_error: {err}",
                    }
                )
                continue

            update_cands.append(
                {
                    "db_title": clean["db_title"],
                    "field": clean["field"],
                    "value": clean["value"],
                    "confidence": clean["confidence"],
                    "source": extractor,
                    "source_tier": source_tier,
                    "evidence_url": clean["evidence_url"],
                    "evidence_quote": clean["evidence_quote"],
                    "proposal_id": pid,
                    "note": (row.get("review_note") or "").strip(),
                }
            )

        elif action == "insert":
            bgm_id = row.get("bgm_id") or payload.get("bgm_id")
            syoboi_tid = row.get("syoboi_tid") or payload.get("syoboi_tid")
            is_dup, possible_dup = check_db_duplicate(
                title=target_title,
                aliases=[str(a) for a in (payload.get("aliases") or []) if a],
                bgm_id=int(bgm_id) if bgm_id is not None and str(bgm_id).isdigit() else None,
                syoboi_tid=int(syoboi_tid) if syoboi_tid is not None and str(syoboi_tid).isdigit() else None,
                dedup_idx=dedup_idx,
            )
            if is_dup:
                extra_review.append(
                    {
                        "severity": "REVIEW",
                        "conflict_flag": "",
                        "kind": "insert",
                        "db_title": target_title,
                        "field": "",
                        "db_value": possible_dup,
                        "proposed_value": target_title,
                        "competing_values": "",
                        "sources": extractor,
                        "confidence": confidence,
                        "source_tier": str(source_tier),
                        "proposal_ids": pid,
                        "evidence_urls": evidence_url,
                        "evidence_quotes": evidence_quote,
                        "reason": f"insert_already_in_db ({possible_dup})",
                    }
                )
                continue

            insert_cands.append(
                {
                    "title": target_title,
                    "title_chi": str(payload.get("title_chi") or ""),
                    "atype": str(payload.get("atype") or "TVA"),
                    "time_begin": str(payload.get("time_begin") or ""),
                    "episode": str(payload.get("episode") or ""),
                    "official_site": str(payload.get("official_site") or ""),
                    "official_twi": str(payload.get("official_twi") or ""),
                    "broadcast_slot": str(payload.get("broadcast_slot") or ""),
                    "stream_platform": str(payload.get("stream_platform") or ""),
                    "cour_type": str(payload.get("cour_type") or ""),
                    "release_mode": str(payload.get("release_mode") or ""),
                    "broadcast_note": str(payload.get("broadcast_note") or ""),
                    "bgm_id": "" if bgm_id is None else str(bgm_id),
                    "syoboi_tid": "" if syoboi_tid is None else str(syoboi_tid),
                    "source": extractor,
                    "source_tier": source_tier,
                    "confidence": "medium" if extractor == "rule_atx" and CONFIDENCE_RANK.get(confidence, 0) > CONFIDENCE_RANK["medium"] else confidence,
                    "evidence_url": evidence_url,
                    "evidence_quote": evidence_quote,
                    "proposal_id": pid,
                    "possible_dup": possible_dup,
                    "note": (row.get("review_note") or "").strip(),
                }
            )

    return update_cands, insert_cands, extra_review


def proposals_from_bgm(bgm_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert bgm_match.generate_proposals rows into standardized update candidates."""
    out: list[dict[str, Any]] = []
    field_map = [
        ("new_bgm_id", "bgm_id"),
        ("new_title_chi", "title_chi"),
        ("new_episode", "episode"),
        ("new_time_begin_date", "time_begin"),
        ("new_official_site", "official_site"),
        ("new_official_twi", "official_twi"),
    ]
    for r in bgm_rows:
        mth = r.get("match") or "NONE"
        if mth == "NONE":
            continue
        note = (r.get("note") or "").strip()
        is_fuzzy = mth.startswith("fuzzy") or mth == "prefix" or "需人工" in note or "疑似重复行" in note or "不一致" in note
        conf = "low" if mth.startswith("fuzzy") else ("medium" if is_fuzzy else "high")
        bid = r.get("bgm_id")
        ev_url = f"https://bgm.tv/subject/{bid}" if bid else ""
        for col, field in field_map:
            raw_val = "" if r.get(col) is None else str(r.get(col)).strip()
            if not raw_val:
                continue
            clean, err = normalize_and_validate_finding(
                {
                    "db_title": r["db_title"],
                    "field": field,
                    "value": raw_val,
                    "confidence": conf,
                    "source": "bangumi",
                    "evidence_url": ev_url,
                    "evidence_quote": f"match={mth} #{bid} {r.get('bgm_name') or ''}".strip(),
                }
            )
            if err or clean is None:
                continue
            out.append(
                {
                    "db_title": clean["db_title"],
                    "field": clean["field"],
                    "value": clean["value"],
                    "confidence": clean["confidence"],
                    "source": "bangumi",
                    "source_tier": 2,
                    "evidence_url": clean["evidence_url"],
                    "evidence_quote": clean["evidence_quote"],
                    "proposal_id": None,
                    "note": note,
                }
            )
    return out


def proposals_from_syoboi(
    db_rows: list[tuple[Any, ...]],
    titles_index: dict[str, dict[str, str]],
    syoboi_details: dict[int, dict[str, str]],
    syoboi_progs: dict[int, list[dict[str, str]]],
    syoboi_channels: dict[str, str],
) -> list[dict[str, Any]]:
    """Extract standardized update candidates from Syoboi details + ProgLookup."""
    exact_map, season_map = build_title_lookup_map(titles_index)
    out: list[dict[str, Any]] = []

    for row in db_rows:
        db_title = row[0]
        tb = row[3]
        atype = (row[5] or "").strip().upper()
        db_ep = row[9]
        existing_tid = row[15]
        if atype in ("MOV", "OVA", "OAD"):
            continue
        tid, mtype = match_db_title(db_title, existing_tid, titles_index, exact_map, season_map)
        if tid is None:
            continue
        det = syoboi_details.get(tid)
        if not det:
            continue
        ev_url = f"https://cal.syoboi.jp/tid/{tid}"
        base_conf = "high" if mtype in ("stored-tid", "exact") else "medium"

        if existing_tid != tid:
            out.append(
                {
                    "db_title": db_title,
                    "field": "syoboi_tid",
                    "value": str(tid),
                    "confidence": base_conf,
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": f"match={mtype} {det.get('Title') or ''}".strip(),
                    "proposal_id": None,
                    "note": "",
                }
            )

        prog_30h, prog_ch, prog_extra = pick_fastest_premiere(syoboi_progs.get(tid, []), syoboi_channels)
        if prog_30h:
            out.append(
                {
                    "db_title": db_title,
                    "field": "time_begin",
                    "value": prog_30h,
                    "confidence": base_conf,
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": f"ProgLookup 最速:{prog_ch} {prog_extra}".strip(),
                    "proposal_id": None,
                    "note": "",
                }
            )

        ep_count = count_episodes_from_subtitles(det.get("SubTitles"))
        if db_ep is None and ep_count is not None and 1 <= ep_count <= 500:
            out.append(
                {
                    "db_title": db_title,
                    "field": "episode",
                    "value": str(ep_count),
                    "confidence": "medium",
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": f"SubTitles count={ep_count}",
                    "proposal_id": None,
                    "note": "",
                }
            )

        hints = infer_broadcast_hints(det.get("Comment"), det.get("FirstCh"), None, title=db_title)
        if hints["slot_hint"]:
            out.append(
                {
                    "db_title": db_title,
                    "field": "broadcast_slot",
                    "value": hints["slot_hint"],
                    "confidence": base_conf,
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": f"FirstCh/Comment -> {hints['slot_hint']}",
                    "proposal_id": None,
                    "note": "",
                }
            )
        if hints["release_hint"]:
            out.append(
                {
                    "db_title": db_title,
                    "field": "release_mode",
                    "value": hints["release_hint"],
                    "confidence": "medium",
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": "Syoboi Comment binge hint",
                    "proposal_id": None,
                    "note": "",
                }
            )
        if hints["cour_hint"] and not hints["cour_hint"].endswith("?"):
            out.append(
                {
                    "db_title": db_title,
                    "field": "cour_type",
                    "value": hints["cour_hint"],
                    "confidence": "medium",
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": "Syoboi Comment cour hint",
                    "proposal_id": None,
                    "note": "",
                }
            )
        if hints["platform_hint"] and (atype == "WEB" or hints["release_hint"] == "binge"):
            out.append(
                {
                    "db_title": db_title,
                    "field": "stream_platform",
                    "value": hints["platform_hint"],
                    "confidence": "medium",
                    "source": "syoboi",
                    "source_tier": 2,
                    "evidence_url": ev_url,
                    "evidence_quote": f"FirstCh/Comment -> {hints['platform_hint']}",
                    "proposal_id": None,
                    "note": "",
                }
            )

    return out


def proposals_from_discover(discover_rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in discover_rows:
        possible_dup = (r.get("possible_dup") or "").strip()
        out.append(
            {
                "title": r["title"],
                "title_chi": r.get("title_chi") or "",
                "atype": r.get("atype") or "TVA",
                "time_begin": r.get("time_begin") or "",
                "episode": r.get("episode") or "",
                "official_site": r.get("official_site") or "",
                "official_twi": r.get("official_twi") or "",
                "broadcast_slot": r.get("broadcast_slot") or "",
                "stream_platform": r.get("stream_platform") or "",
                "cour_type": r.get("cour_type") or "",
                "release_mode": r.get("release_mode") or "",
                "broadcast_note": r.get("broadcast_note") or "",
                "bgm_id": r.get("bgm_id") or "",
                "syoboi_tid": r.get("syoboi_tid") or "",
                "source": r.get("sources") or "discover",
                "source_tier": 2,
                "confidence": "medium" if possible_dup else "high",
                "evidence_url": "",
                "evidence_quote": r.get("note") or "",
                "proposal_id": None,
                "possible_dup": possible_dup,
                "note": r.get("note") or "",
            }
        )
    return out


def proposals_from_external(raw_findings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    update_cands: list[dict[str, Any]] = []
    extra_review: list[dict[str, str]] = []
    for raw in raw_findings:
        clean, err = normalize_and_validate_finding(raw)
        if err or clean is None:
            extra_review.append(
                {
                    "severity": "REVIEW",
                    "conflict_flag": "",
                    "kind": "update",
                    "db_title": str(raw.get("db_title") or raw.get("title") or ""),
                    "field": str(raw.get("field") or ""),
                    "db_value": "",
                    "proposed_value": str(raw.get("value") or ""),
                    "competing_values": "",
                    "sources": str(raw.get("source") or "external"),
                    "confidence": str(raw.get("confidence") or ""),
                    "source_tier": "2",
                    "proposal_ids": "",
                    "evidence_urls": str(raw.get("evidence_url") or ""),
                    "evidence_quotes": str(raw.get("evidence_quote") or ""),
                    "reason": f"validation_error: {err}",
                }
            )
            continue
        update_cands.append(
            {
                "db_title": clean["db_title"],
                "field": clean["field"],
                "value": clean["value"],
                "confidence": clean["confidence"],
                "source": clean["source"] or "external",
                "source_tier": 2,
                "evidence_url": clean["evidence_url"],
                "evidence_quote": clean["evidence_quote"],
                "proposal_id": None,
                "note": "",
            }
        )
    return update_cands, extra_review


def _join_unique(values: list[str], sep: str = " | ") -> str:
    seen: list[str] = []
    for v in values:
        s = (v or "").strip()
        if s and s not in seen:
            seen.append(s)
    return sep.join(seen)


def merge_weekly_proposals(
    *,
    live_by_title: dict[str, dict[str, Any]],
    update_candidates: list[dict[str, Any]],
    insert_candidates: list[dict[str, Any]],
    extra_review: list[dict[str, str]] | None = None,
    min_confidence: str = "high",
) -> dict[str, Any]:
    """Merge multi-source update and insert candidates, surfacing conflicts cleanly."""
    min_rank = CONFIDENCE_RANK[min_confidence]
    review_rows: list[dict[str, str]] = list(extra_review or [])
    plan_by_title: dict[str, dict[str, Any]] = {}
    already_satisfied = 0

    # Group update candidates by (db_title, field)
    grouped_updates: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in update_candidates:
        grouped_updates.setdefault((c["db_title"], c["field"]), []).append(c)

    for (title, field), group in sorted(grouped_updates.items()):
        live = live_by_title.get(title)
        all_pids = [c["proposal_id"] for c in group if c.get("proposal_id")]
        all_sources = _join_unique([c["source"] for c in group], ",")
        all_urls = _join_unique([c.get("evidence_url") or "" for c in group])
        all_quotes = _join_unique([c.get("evidence_quote") or "" for c in group])
        best_tier = min(int(c.get("source_tier") or 2) for c in group)
        rep = max(group, key=lambda g: (CONFIDENCE_RANK.get(g["confidence"], 0), -(int(g.get("source_tier") or 2))))

        if live is None:
            review_rows.append(
                {
                    "severity": "REVIEW",
                    "conflict_flag": "",
                    "kind": "update",
                    "db_title": title,
                    "field": field,
                    "db_value": "",
                    "proposed_value": _join_unique([c["value"] for c in group]),
                    "competing_values": "",
                    "sources": all_sources,
                    "confidence": rep["confidence"],
                    "source_tier": str(best_tier),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": "title_not_in_db",
                }
            )
            continue

        db_raw = live.get(field)
        db_val_str = "" if db_raw is None else str(db_raw).strip()
        distinct_vals = sorted({c["value"] for c in group})

        chosen_val: str | None = None
        superseded_pids: list[str] = []
        adopted_pids: list[str] = []

        if len(distinct_vals) == 1:
            chosen_val = distinct_vals[0]
            adopted_pids = list(all_pids)
        elif field == "time_begin":
            # If a non-AT-X source provides an earlier or equal full HH:MM than AT-X, AT-X airing
            # later is expected (not a conflict) and should be superseded by the earlier source.
            effective_group = group
            pre_superseded: list[str] = []
            non_atx = [c for c in group if c["source"] != "rule_atx"]
            atx_items = [c for c in group if c["source"] == "rule_atx"]
            non_atx_full = [c["value"] for c in non_atx if time_specificity(c["value"]) == 4]
            atx_full = [c["value"] for c in atx_items if time_specificity(c["value"]) == 4]
            if non_atx_full and atx_full and min(non_atx_full) <= min(atx_full):
                earliest_non_atx = min(non_atx_full)
                if all(v >= earliest_non_atx for v in atx_full):
                    effective_group = non_atx
                    for c in atx_items:
                        pid = c.get("proposal_id")
                        if pid:
                            if c["value"] == earliest_non_atx:
                                adopted_pids.append(pid)
                            else:
                                pre_superseded.append(pid)

            eff_distinct = sorted({c["value"] for c in effective_group})
            most_specific = max(eff_distinct, key=lambda v: (time_specificity(v), v))
            if len(eff_distinct) == 1:
                chosen_val = eff_distinct[0]
                adopted_pids.extend(c["proposal_id"] for c in effective_group if c.get("proposal_id"))
                superseded_pids.extend(pre_superseded)
            elif all(_time_values_compatible(v, most_specific) for v in eff_distinct):
                chosen_val = most_specific
                for c in effective_group:
                    pid = c.get("proposal_id")
                    if not pid:
                        continue
                    if c["value"] == chosen_val:
                        adopted_pids.append(pid)
                    else:
                        superseded_pids.append(pid)
                superseded_pids.extend(pre_superseded)
            else:
                competing = " | ".join(
                    f"{v} [{_join_unique([c['source'] for c in group if c['value'] == v], ',')}]"
                    for v in distinct_vals
                )
                review_rows.append(
                    {
                        "severity": "RED_CONFLICT",
                        "conflict_flag": "RED_CONFLICT",
                        "kind": "update",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": most_specific,
                        "competing_values": competing,
                        "sources": all_sources,
                        "confidence": rep["confidence"],
                        "source_tier": str(best_tier),
                        "proposal_ids": ",".join(all_pids),
                        "evidence_urls": all_urls,
                        "evidence_quotes": all_quotes,
                        "reason": f"multi_source_time_conflict ({len(distinct_vals)} values)",
                    }
                )
                continue
        else:
            competing = " | ".join(
                f"{v} [{_join_unique([c['source'] for c in group if c['value'] == v], ',')}]"
                for v in distinct_vals
            )
            review_rows.append(
                {
                    "severity": "RED_CONFLICT",
                    "conflict_flag": "RED_CONFLICT",
                    "kind": "update",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": "",
                    "competing_values": competing,
                    "sources": all_sources,
                    "confidence": rep["confidence"],
                    "source_tier": str(best_tier),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": f"multi_source_conflict ({len(distinct_vals)} values)",
                }
            )
            continue

        assert chosen_val is not None

        if db_val_str == chosen_val:
            already_satisfied += 1
            if all_pids:
                plan_row = plan_by_title.setdefault(
                    title,
                    {
                        "db_title": title,
                        "old_time_begin": str(live.get("time_begin") or ""),
                        "_ev": [],
                        "_pids": [],
                        "_sup_pids": [],
                    },
                )
                plan_row["_sup_pids"].extend(all_pids)
            continue

        # Policy checks
        if field in ("web", "web_note", "disc_release"):
            atype = (live.get("atype") or "").strip().upper()
            if atype not in ("MOV", "OVA", "OAD"):
                review_rows.append(
                    {
                        "severity": "REVIEW",
                        "conflict_flag": "",
                        "kind": "update",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": chosen_val,
                        "competing_values": "",
                        "sources": all_sources,
                        "confidence": rep["confidence"],
                        "source_tier": str(best_tier),
                        "proposal_ids": ",".join(all_pids),
                        "evidence_urls": all_urls,
                        "evidence_quotes": all_quotes,
                        "reason": f"policy_skip: {field} only for MOV/OVA (got {atype})",
                    }
                )
                continue

        if field == "stream_platform":
            atype = (live.get("atype") or "").strip().upper()
            rm = (live.get("release_mode") or "").strip().lower()
            proposed_rms = {c["value"] for c in grouped_updates.get((title, "release_mode"), [])}
            if atype == "TVA" and rm != "binge" and proposed_rms != {"binge"}:
                review_rows.append(
                    {
                        "severity": "REVIEW",
                        "conflict_flag": "",
                        "kind": "update",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": chosen_val,
                        "competing_values": "",
                        "sources": all_sources,
                        "confidence": rep["confidence"],
                        "source_tier": str(best_tier),
                        "proposal_ids": ",".join(all_pids),
                        "evidence_urls": all_urls,
                        "evidence_quotes": all_quotes,
                        "reason": "policy_skip: stream_platform only for WEB or binge TVA",
                    }
                )
                continue

        # DB value / specificity guard
        if field == "time_begin":
            old_spec = time_specificity(db_val_str)
            new_spec = time_specificity(chosen_val)
            if old_spec >= 4 or new_spec <= old_spec:
                review_rows.append(
                    {
                        "severity": "RED_CONFLICT",
                        "conflict_flag": "RED_CONFLICT",
                        "kind": "update",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": chosen_val,
                        "competing_values": f"db={db_val_str} vs proposed={chosen_val}",
                        "sources": all_sources,
                        "confidence": rep["confidence"],
                        "source_tier": str(best_tier),
                        "proposal_ids": ",".join(all_pids),
                        "evidence_urls": all_urls,
                        "evidence_quotes": all_quotes,
                        "reason": f"time_conflict_or_not_more_specific (old_rank={old_spec}, new_rank={new_spec})",
                    }
                )
                continue
        elif db_val_str:
            review_rows.append(
                {
                    "severity": "RED_CONFLICT",
                    "conflict_flag": "RED_CONFLICT",
                    "kind": "update",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": chosen_val,
                    "competing_values": f"db={db_val_str} vs proposed={chosen_val}",
                    "sources": all_sources,
                    "confidence": rep["confidence"],
                    "source_tier": str(best_tier),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": "db_already_has_different_value",
                }
            )
            continue

        chosen_group = [c for c in group if c["value"] == chosen_val]
        if field == "time_begin" and chosen_group and all(c["source"] == "rule_atx" for c in chosen_group):
            chosen_tier = min(int(c.get("source_tier") or 3) for c in chosen_group)
            review_rows.append(
                {
                    "severity": "REVIEW",
                    "conflict_flag": "",
                    "kind": "update",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": chosen_val,
                    "competing_values": "",
                    "sources": all_sources,
                    "confidence": "medium",
                    "source_tier": str(chosen_tier),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": "atx_not_guaranteed_fastest (verify earliest Japan premiere)",
                }
            )
            continue

        best_for_chosen = max(chosen_group, key=lambda g: CONFIDENCE_RANK.get(g["confidence"], 0))
        if CONFIDENCE_RANK.get(best_for_chosen["confidence"], 0) < min_rank:
            review_rows.append(
                {
                    "severity": "REVIEW",
                    "conflict_flag": "",
                    "kind": "update",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": chosen_val,
                    "competing_values": "",
                    "sources": all_sources,
                    "confidence": best_for_chosen["confidence"],
                    "source_tier": str(best_tier),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": f"below_min_confidence ({best_for_chosen['confidence']} < {min_confidence})",
                }
            )
            continue

        plan_row = plan_by_title.setdefault(
            title,
            {
                "db_title": title,
                "old_time_begin": str(live.get("time_begin") or ""),
                "_ev": [],
                "_pids": [],
                "_sup_pids": [],
            },
        )
        plan_row[PLAN_COLUMN_MAP[field]] = chosen_val
        plan_row["_ev"].append(f"{field}[{all_sources}]:{all_urls or all_quotes}")
        for pid in adopted_pids:
            plan_row["_pids"].append(f"{field}:{pid}")
        plan_row["_sup_pids"].extend(superseded_pids)

    update_plan_rows: list[dict[str, str]] = []
    for title in sorted(plan_by_title.keys()):
        raw_row = plan_by_title[title]
        has_ops = any(col in raw_row for col in PLAN_COLUMN_MAP.values())
        if not has_ops and not raw_row["_sup_pids"]:
            continue
        row = {col: "" for col in WEEKLY_UPDATE_PLAN_FIELDS}
        for col in WEEKLY_UPDATE_PLAN_FIELDS:
            if col in raw_row:
                row[col] = str(raw_row[col])
        row["evidence"] = " | ".join(raw_row["_ev"])
        row["proposal_ids"] = _join_unique(raw_row["_pids"], ",")
        row["superseded_proposal_ids"] = _join_unique(raw_row["_sup_pids"], ",")
        update_plan_rows.append(row)

    # Merge insert candidates by canonical key
    grouped_inserts: dict[str, list[dict[str, Any]]] = {}
    for ic in insert_candidates:
        key = season_norm_title(ic["title"]) or loose_title(ic["title"]) or norm_title(ic["title"])
        grouped_inserts.setdefault(key, []).append(ic)

    insert_plan_rows: list[dict[str, str]] = []
    for key in sorted(grouped_inserts.keys()):
        group = grouped_inserts[key]
        # Prefer bangumi/syoboi/tier-1 title
        group_sorted = sorted(group, key=lambda g: (int(g.get("source_tier") or 2), 0 if g.get("bgm_id") else 1, g["title"]))
        rep = group_sorted[0]
        all_pids = [g["proposal_id"] for g in group if g.get("proposal_id")]
        all_sources = _join_unique([g["source"] for g in group], "+")
        all_urls = _join_unique([g.get("evidence_url") or "" for g in group])
        all_quotes = _join_unique([g.get("evidence_quote") or "" for g in group])
        possible_dup = _join_unique([g.get("possible_dup") or "" for g in group])

        merged: dict[str, str] = {}
        conflicts: list[str] = []
        scalar_cols = [
            "title",
            "title_chi",
            "atype",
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
        ]
        for col in scalar_cols:
            vals = _join_unique([str(g.get(col) or "") for g in group], "\0").split("\0")
            vals = [v for v in vals if v]
            if not vals:
                merged[col] = ""
            elif len(vals) == 1 or col == "title":
                merged[col] = vals[0]
            else:
                merged[col] = vals[0]
                conflicts.append(f"{col}:{' vs '.join(vals)}")

        tb_vals = [str(g.get("time_begin") or "").strip() for g in group if str(g.get("time_begin") or "").strip()]
        tb_vals = sorted(set(tb_vals))
        if not tb_vals:
            merged["time_begin"] = ""
        elif len(tb_vals) == 1:
            merged["time_begin"] = tb_vals[0]
        else:
            most_spec = max(tb_vals, key=lambda v: (time_specificity(v), v))
            if all(_time_values_compatible(v, most_spec) for v in tb_vals):
                merged["time_begin"] = most_spec
            else:
                merged["time_begin"] = most_spec
                conflicts.append(f"time_begin:{' vs '.join(tb_vals)}")

        has_red = bool(conflicts) or bool(possible_dup)
        if conflicts:
            review_rows.append(
                {
                    "severity": "RED_CONFLICT",
                    "conflict_flag": "RED_CONFLICT",
                    "kind": "insert",
                    "db_title": merged["title"],
                    "field": "insert",
                    "db_value": possible_dup,
                    "proposed_value": merged["time_begin"],
                    "competing_values": "; ".join(conflicts),
                    "sources": all_sources,
                    "confidence": rep["confidence"],
                    "source_tier": str(min(int(g.get("source_tier") or 2) for g in group)),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": "insert_multi_source_conflict",
                }
            )
            continue

        if possible_dup:
            review_rows.append(
                {
                    "severity": "RED_CONFLICT",
                    "conflict_flag": "RED_CONFLICT",
                    "kind": "insert",
                    "db_title": merged["title"],
                    "field": "insert",
                    "db_value": possible_dup,
                    "proposed_value": merged["time_begin"],
                    "competing_values": f"possible_dup={possible_dup}",
                    "sources": all_sources,
                    "confidence": rep["confidence"],
                    "source_tier": str(min(int(g.get("source_tier") or 2) for g in group)),
                    "proposal_ids": ",".join(all_pids),
                    "evidence_urls": all_urls,
                    "evidence_quotes": all_quotes,
                    "reason": "insert_possible_duplicate",
                }
            )

        notes = _join_unique([g.get("note") or "" for g in group], "; ")
        if all_urls:
            notes = _join_unique([notes, all_urls], "; ")
        insert_plan_rows.append(
            {
                **merged,
                "sources": all_sources,
                "possible_dup": possible_dup,
                "note": notes,
                "proposal_ids": ",".join(all_pids),
                "superseded_proposal_ids": "",
            }
        )

    review_rows.sort(
        key=lambda r: (
            SEVERITY_RANK.get(r["severity"], 9),
            r["db_title"],
            r["field"],
        )
    )

    return {
        "update_plan_rows": update_plan_rows,
        "insert_plan_rows": insert_plan_rows,
        "review_rows": review_rows,
        "already_satisfied": already_satisfied,
    }


def render_weekly_report(
    *,
    result: dict[str, Any],
    counts_by_source: dict[str, int],
    seasons: list[str],
    update_plan_path: Path,
    insert_plan_path: Path,
    review_out_path: Path,
    proposals_table_exists: bool,
) -> str:
    review_rows: list[dict[str, str]] = result["review_rows"]
    red_rows = [r for r in review_rows if r["severity"] == "RED_CONFLICT"]
    other_review = [r for r in review_rows if r["severity"] != "RED_CONFLICT"]
    update_rows = result["update_plan_rows"]
    insert_rows = result["insert_plan_rows"]

    lines: list[str] = [
        f"# 每周多源合流复核单（{', '.join(seasons) if seasons else 'custom'}）",
        "",
        f"- 生成时间：{dt.datetime.now(tz=JST).strftime('%Y-%m-%d %H:%M JST')}",
        f"- `feed_manager.anime_proposals` 状态：{'已连接' if proposals_table_exists else '表尚未迁移（已跳过）'}",
        f"- 四路输入计数：proposals={counts_by_source.get('anime_proposals', 0)}, "
        f"bangumi={counts_by_source.get('bangumi', 0)}, syoboi={counts_by_source.get('syoboi', 0)}, "
        f"external={counts_by_source.get('external', 0)}",
        f"- 汇总产出：可执行更新 **{len(update_rows)}** 行 (`{update_plan_path}`), "
        f"候选新增 **{len(insert_rows)}** 条 (`{insert_plan_path}`), "
        f"🔴 冲突 **{len(red_rows)}** 项, 待复核 **{len(other_review)}** 项 (`{review_out_path}`)",
        "",
        "## 🔴 冲突标红（必须人工裁决）",
        "",
    ]

    if not red_rows:
        lines.append("无红灯冲突。")
    else:
        lines.extend(
            [
                "| 标记 | 类型 | 作品 | 字段 | 库内现值 | 冲突候选值 | 来源 | 原因 | 出处 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for r in red_rows:
            badge = '<span style="color:#d1242f">🔴 CONFLICT</span>'
            competing = (r["competing_values"] or r["proposed_value"]).replace("|", "\\|")
            db_v = (r["db_value"] or "—").replace("|", "\\|")
            url = (r["evidence_urls"] or "—").replace("|", "\\|")
            lines.append(
                f"| {badge} | `{r['kind']}` | {r['db_title']} | `{r['field']}` | `{db_v}` | {competing} | {r['sources']} | {r['reason']} | {url} |"
            )

    lines.extend(["", "## 🟡 其他待复核条目", ""])
    if not other_review:
        lines.append("无。")
    else:
        lines.extend(
            [
                "| 类型 | 作品 | 字段 | 建议值 | 置信度 | 来源 | 原因 |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for r in other_review[:80]:
            lines.append(
                f"| `{r['kind']}` | {r['db_title']} | `{r['field']}` | `{r['proposed_value']}` | `{r['confidence']}` | {r['sources']} | {r['reason']} |"
            )
        if len(other_review) > 80:
            lines.append(f"\n...（另有 {len(other_review) - 80} 条详见 `{review_out_path}`）")

    lines.extend(
        [
            "",
            "## 🟢 下一步落地命令",
            "",
            "```powershell",
            f"python scripts/apply_plan.py --plan {update_plan_path}",
            f"python scripts/apply_plan.py --plan {update_plan_path} --run",
            f"# 如需新增条目：",
            f"python scripts/apply_plan.py --insert-plan {insert_plan_path} --run --confirm-insert",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Merge pending FeedManager anime_proposals with Bangumi, Syoboi, and external findings."
    )
    parser.add_argument("--seasons", nargs="*", default=[], help="Target seasons, e.g. 2027-01 2027-04")
    parser.add_argument("--time1", type=str, default="", help="Start date inclusive (YYYY-MM-DD)")
    parser.add_argument("--time2", type=str, default="", help="End date exclusive (YYYY-MM-DD)")
    parser.add_argument("--no-tba", action="store_true", help="Do not include TBA/2099 rows")
    parser.add_argument("--env", type=Path, default=Path("env.txt"))
    parser.add_argument("--dump", type=Path, default=None, help="Local Bangumi dump dir or subject.jsonlines")
    parser.add_argument("--bgm-cache", type=Path, default=BGM_CACHE_DIR)
    parser.add_argument("--syoboi-cache", type=Path, default=SYOBOI_CACHE_DIR)
    parser.add_argument("--external", nargs="*", type=Path, default=[], help="External findings files")
    parser.add_argument("--skip-bangumi", action="store_true")
    parser.add_argument("--skip-syoboi", action="store_true")
    parser.add_argument("--offline-syoboi", action="store_true")
    parser.add_argument("--no-prog-lookup", action="store_true")
    parser.add_argument("--recent-tids", type=int, default=250)
    parser.add_argument("--min-confidence", choices=["high", "medium", "low"], default="high")
    parser.add_argument("--update-plan-out", type=Path, default=Path("work/weekly_update_plan.tsv"))
    parser.add_argument("--insert-plan-out", type=Path, default=Path("work/weekly_insert_plan.tsv"))
    parser.add_argument("--review-out", type=Path, default=Path("work/weekly_review.tsv"))
    parser.add_argument("--report-out", type=Path, default=Path("work/weekly_review_report.md"))
    args = parser.parse_args()

    if args.time1 and args.time2:
        seasons: list[str] = []
        time1, time2 = args.time1, args.time2
    else:
        seasons = args.seasons or default_target_seasons()
        bounds = [season_to_date_bounds(s) for s in seasons]
        time1 = min(b[0] for b in bounds)
        time2 = max(b[1] for b in bounds)

    live_by_title, all_db_rows = fetch_live_anime_data(args.env)
    dedup_rows = [(r[0], r[1], r[8], r[15], r[3]) for r in all_db_rows]
    dedup_idx = build_db_dedup_index(dedup_rows)

    # Filter DB rows in window (+ current/future TBA) for Bangumi / Syoboi
    include_tba = not args.no_tba
    cur_year = dt.datetime.now(tz=JST).year
    tba_re = re.compile(r"^(?:2099-\d{2}-\d{2}|(\d{4})-12-31)$")

    def is_active_tba(tb: str | None) -> bool:
        if not tb:
            return False
        m = tba_re.match(tb.strip())
        if not m:
            return False
        return m.group(1) is None or int(m.group(1)) >= cur_year

    window_db_rows = [
        r
        for r in all_db_rows
        if (r[3] and time1 <= r[3] < time2) or (include_tba and is_active_tba(r[3]))
    ]

    raw_proposals, proposals_table_exists = fetch_pending_anime_proposals(args.env)
    p_updates, p_inserts, p_review = proposals_from_anime_proposals(raw_proposals, live_by_title, dedup_idx)

    update_candidates: list[dict[str, Any]] = list(p_updates)
    insert_candidates: list[dict[str, Any]] = list(p_inserts)
    extra_review: list[dict[str, str]] = list(p_review)

    subjects: list[dict[str, Any]] = []
    if not args.skip_bangumi:
        subject_file = resolve_subject_jsonlines(dump_path=args.dump, cache_dir=args.bgm_cache)
        subjects, _ = load_anime_subjects(subject_file)
        bgm_raw, _ = generate_bgm_proposals(window_db_rows, subjects)
        bgm_updates = proposals_from_bgm(bgm_raw)
        update_candidates.extend(bgm_updates)
    else:
        bgm_updates = []

    syoboi_index: dict[str, dict[str, str]] = {}
    syoboi_details: dict[int, dict[str, str]] = {}
    syoboi_progs: dict[int, list[dict[str, str]]] = {}
    syoboi_channels: dict[str, str] = {}
    syoboi_updates: list[dict[str, Any]] = []

    if not args.skip_syoboi:
        idx_path = args.syoboi_cache / "titles_index.json"
        ch_path = args.syoboi_cache / "channels.json"
        if args.offline_syoboi:
            if idx_path.exists():
                syoboi_index = json.loads(idx_path.read_text(encoding="utf-8")).get("titles") or {}
            if ch_path.exists():
                syoboi_channels = json.loads(ch_path.read_text(encoding="utf-8"))
            det_cache_path = args.syoboi_cache / "details_cache.json"
            if det_cache_path.exists():
                raw_det = json.loads(det_cache_path.read_text(encoding="utf-8"))
                syoboi_details = {int(k): v for k, v in raw_det.items()}
        else:
            syoboi_index = sync_title_index(args.syoboi_cache)
            syoboi_channels = sync_channels(args.syoboi_cache)
            exact_map, season_map = build_title_lookup_map(syoboi_index)
            tids: set[int] = set()
            for r in window_db_rows:
                tid, _ = match_db_title(r[0], r[15], syoboi_index, exact_map, season_map)
                if tid is not None:
                    tids.add(tid)
            top_tids = sorted((int(k) for k in syoboi_index.keys()), reverse=True)[: args.recent_tids]
            tids.update(top_tids)
            if tids:
                syoboi_details = fetch_title_details(sorted(tids))
            if not args.no_prog_lookup and tids:
                # ProgLookup for matched window TIDs + upcoming season Syoboi-only TIDs
                prog_tids: list[int] = []
                for tid in sorted(tids):
                    det = syoboi_details.get(tid)
                    if det:
                        fy, fm = det.get("FirstYear") or "", det.get("FirstMonth") or ""
                        if fy.isdigit() and fm.isdigit():
                            ym_start = f"{int(fy):04d}-{int(fm):02d}-01"
                            if time1 <= ym_start < time2:
                                prog_tids.append(tid)
                                continue
                    if any(
                        match_db_title(r[0], r[15], syoboi_index, exact_map, season_map)[0] == tid
                        for r in window_db_rows
                    ):
                        prog_tids.append(tid)
                if prog_tids:
                    syoboi_progs = fetch_episode1_programs(sorted(set(prog_tids)))

        syoboi_updates = proposals_from_syoboi(
            window_db_rows, syoboi_index, syoboi_details, syoboi_progs, syoboi_channels
        )
        update_candidates.extend(syoboi_updates)

    if subjects or syoboi_details:
        discovered = discover_missing_entries(
            db_rows=dedup_rows,
            subjects=subjects,
            time1=time1,
            time2=time2,
            syoboi_details=syoboi_details,
            syoboi_progs=syoboi_progs,
            syoboi_channels=syoboi_channels,
            syoboi_index=syoboi_index,
        )
        insert_candidates.extend(proposals_from_discover(discovered))

    ext_paths = list(args.external)
    if not ext_paths and Path("work/external_findings.json").exists():
        ext_paths = [Path("work/external_findings.json")]
    ext_raw = load_findings(ext_paths) if ext_paths else []
    ext_updates, ext_review = proposals_from_external(ext_raw)
    update_candidates.extend(ext_updates)
    extra_review.extend(ext_review)

    result = merge_weekly_proposals(
        live_by_title=live_by_title,
        update_candidates=update_candidates,
        insert_candidates=insert_candidates,
        extra_review=extra_review,
        min_confidence=args.min_confidence,
    )

    for out_path, fieldnames, rows in [
        (args.update_plan_out, WEEKLY_UPDATE_PLAN_FIELDS, result["update_plan_rows"]),
        (args.insert_plan_out, WEEKLY_INSERT_PLAN_FIELDS, result["insert_plan_rows"]),
        (args.review_out, WEEKLY_REVIEW_FIELDS, result["review_rows"]),
    ]:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, delimiter="\t", extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    counts_by_source = {
        "anime_proposals": len(raw_proposals),
        "bangumi": len(bgm_updates),
        "syoboi": len(syoboi_updates),
        "external": len(ext_raw),
    }
    report_text = render_weekly_report(
        result=result,
        counts_by_source=counts_by_source,
        seasons=seasons or [f"{time1}..{time2}"],
        update_plan_path=args.update_plan_out,
        insert_plan_path=args.insert_plan_out,
        review_out_path=args.review_out,
        proposals_table_exists=proposals_table_exists,
    )
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.write_text(report_text, encoding="utf-8")

    n_red = sum(1 for r in result["review_rows"] if r["severity"] == "RED_CONFLICT")
    print(
        f"Collected weekly proposals ({counts_by_source}): "
        f"update_plan={len(result['update_plan_rows'])}, "
        f"insert_plan={len(result['insert_plan_rows'])}, "
        f"red_conflicts={n_red}, "
        f"review={len(result['review_rows'])}, "
        f"already_satisfied={result['already_satisfied']} -> {args.report_out}"
    )


if __name__ == "__main__":
    main()
