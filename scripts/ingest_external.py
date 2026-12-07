#!/usr/bin/env python3
"""Validate external crawler findings (Dot/Cue JSON/JSONL/Markdown) and emit apply_plan TSVs.

- Read-only against PostgreSQL (never writes to DB).
- Accepts JSON array, {"findings": [...]}, JSONL, or Markdown containing ```json ... ``` blocks.
- Validates field names, enum values, episode bounds, 30h JST time formats, URLs, and the
  stream_platform exclusivity rule (no platform tag on non-binge TVA).
- Splits findings into:
  1) --out (default work/external_update_plan.tsv): clean, high-confidence fills / placeholder
     upgrades directly runnable via `python scripts/apply_plan.py --plan ...`.
  2) --review-out (default work/external_review.tsv): conflicts against existing DB values,
     multi-source disagreements, low-confidence hints, or validation warnings for human review.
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
from bgm_match import classify_db_time_begin  # noqa: E402
from db_config import connect_db  # noqa: E402
from export_schedule import (  # noqa: E402
    COUR_TYPE_META,
    RELEASE_MODE_META,
    normalize_url,
    parse_time_begin,
)

VALID_COUR_TYPES = set(COUR_TYPE_META.keys())
VALID_RELEASE_MODES = set(RELEASE_MODE_META.keys())
CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}

FIELD_ALIASES: dict[str, str] = {
    "title_zh": "title_chi",
    "title_chi": "title_chi",
    "official_site": "official_site",
    "official_x": "official_twi",
    "official_twi": "official_twi",
    "episode": "episode",
    "episodes": "episode",
    "time_begin": "time_begin",
    "release_date": "time_begin",
    "cour_type": "cour_type",
    "release_mode": "release_mode",
    "broadcast_slot": "broadcast_slot",
    "stream_platform": "stream_platform",
    "broadcast_note": "broadcast_note",
    "bgm_id": "bgm_id",
    "syoboi_tid": "syoboi_tid",
    "web": "web",
    "web_date": "web",
    "streaming_date": "web",
    "web_note": "web_note",
    "streaming_note": "web_note",
    "disc_release": "disc_release",
    "disc_release_date": "disc_release",
    "bd_release": "disc_release",
    "bd_date": "disc_release",
}

PLAN_COLUMN_MAP: dict[str, str] = {
    "time_begin": "new_time_begin",
    "title_chi": "new_title_chi",
    "official_site": "new_official_site",
    "official_twi": "new_official_twi",
    "episode": "new_episode",
    "cour_type": "new_cour_type",
    "release_mode": "new_release_mode",
    "broadcast_slot": "new_broadcast_slot",
    "stream_platform": "new_stream_platform",
    "broadcast_note": "new_broadcast_note",
    "bgm_id": "new_bgm_id",
    "syoboi_tid": "new_syoboi_tid",
    "web": "new_web",
    "web_note": "new_web_note",
    "disc_release": "new_disc_release",
}

UPDATE_PLAN_FIELDS = [
    "db_title",
    "old_time_begin",
    "new_time_begin",
    "new_title_chi",
    "new_episode",
    "new_official_site",
    "new_official_twi",
    "new_cour_type",
    "new_release_mode",
    "new_broadcast_slot",
    "new_stream_platform",
    "new_broadcast_note",
    "new_bgm_id",
    "new_syoboi_tid",
    "new_web",
    "new_web_note",
    "new_disc_release",
    "evidence",
]

REVIEW_FIELDS = [
    "reason",
    "db_title",
    "field",
    "db_value",
    "proposed_value",
    "confidence",
    "source",
    "evidence_url",
    "evidence_quote",
    "checked_at",
]

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.S | re.I)
TIME_30H_FULL_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})(?::(\d{2}))?$")
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_findings_text(raw: str) -> list[dict[str, Any]]:
    """Parse findings from a JSON array, {'findings': [...]}, JSONL, or Markdown json fences."""
    text = (raw or "").lstrip("\ufeff").strip()
    if not text:
        return []

    def unpack(obj: Any) -> list[dict[str, Any]]:
        if isinstance(obj, list):
            return [x for x in obj if isinstance(x, dict)]
        if isinstance(obj, dict):
            if isinstance(obj.get("findings"), list):
                return [x for x in obj["findings"] if isinstance(x, dict)]
            if isinstance(obj.get("items"), list):
                return [x for x in obj["items"] if isinstance(x, dict)]
            return [obj]
        return []

    # 1) Direct JSON
    try:
        return unpack(json.loads(text))
    except json.JSONDecodeError:
        pass

    # 2) Markdown ```json ... ``` blocks
    fenced = JSON_FENCE_RE.findall(text)
    if fenced:
        items: list[dict[str, Any]] = []
        for block in fenced:
            try:
                items.extend(unpack(json.loads(block)))
            except json.JSONDecodeError:
                continue
        if items:
            return items

    # 3) JSONL fallback
    jsonl_items: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                jsonl_items.append(obj)
        except json.JSONDecodeError:
            continue
    return jsonl_items


def load_findings(paths: list[Path]) -> list[dict[str, Any]]:
    all_items: list[dict[str, Any]] = []
    for p in paths:
        if p.suffix.lower() == ".tsv":
            with p.open("r", encoding="utf-8-sig", newline="") as f:
                all_items.extend(dict(r) for r in csv.DictReader(f, delimiter="\t"))
        else:
            all_items.extend(parse_findings_text(p.read_text(encoding="utf-8")))
    return all_items


def normalize_and_validate_finding(raw: dict[str, Any]) -> tuple[dict[str, str] | None, str]:
    """Validate and canonicalize a single finding. Returns (clean_finding, error_reason)."""
    title = str(raw.get("db_title") or raw.get("title") or "").strip()
    if not title:
        return None, "missing db_title"

    raw_field = str(raw.get("field") or "").strip().lower()
    field = FIELD_ALIASES.get(raw_field)
    if not field:
        return None, f"unsupported field: {raw_field!r}"

    val_raw = "" if raw.get("value") is None else str(raw.get("value")).strip()
    if not val_raw:
        return None, f"empty value for {field}"

    confidence = str(raw.get("confidence") or "medium").strip().lower()
    if confidence not in CONFIDENCE_RANK:
        return None, f"invalid confidence: {confidence!r}"

    evidence_url_raw = str(raw.get("evidence_url") or "").strip()
    evidence_url = normalize_url(evidence_url_raw, strict=False) if evidence_url_raw else None
    if evidence_url_raw and not evidence_url:
        return None, f"invalid evidence_url: {evidence_url_raw!r}"

    # Field-specific validation & canonicalization
    canonical_val = val_raw
    if field == "episode":
        if not val_raw.isdigit() or not (1 <= int(val_raw) <= 500):
            return None, f"invalid episode value: {val_raw!r}"
        canonical_val = str(int(val_raw))
    elif field in ("bgm_id", "syoboi_tid"):
        if not val_raw.isdigit() or int(val_raw) <= 0:
            return None, f"invalid {field}: {val_raw!r}"
        canonical_val = str(int(val_raw))
    elif field == "cour_type":
        if val_raw not in VALID_COUR_TYPES:
            return None, f"invalid cour_type: {val_raw!r}"
    elif field == "release_mode":
        if val_raw not in VALID_RELEASE_MODES:
            return None, f"invalid release_mode: {val_raw!r}"
    elif field == "official_site":
        u = normalize_url(val_raw, strict=False)
        if not u:
            return None, f"invalid official_site URL: {val_raw!r}"
        canonical_val = u
    elif field == "official_twi":
        u = normalize_url(val_raw, is_x=True, strict=False)
        if not u:
            return None, f"invalid official_twi URL: {val_raw!r}"
        canonical_val = u
    elif field in ("web", "disc_release"):
        if not DATE_ONLY_RE.match(val_raw):
            return None, f"invalid {field} date format (want YYYY-MM-DD): {val_raw!r}"
        try:
            canonical_val = dt.date.fromisoformat(val_raw).isoformat()
        except ValueError as exc:
            return None, f"invalid {field} date: {exc}"
    elif field == "time_begin":
        m_full = TIME_30H_FULL_RE.match(val_raw)
        if m_full:
            d_part, hh, mm, ss = m_full.group(1), m_full.group(2), m_full.group(3), m_full.group(4) or "00"
            canonical_val = f"{d_part} {hh}:{mm}:{ss}"
        elif not DATE_ONLY_RE.match(val_raw):
            return None, f"invalid time_begin format: {val_raw!r}"
        try:
            parse_time_begin(canonical_val)
        except ValueError as exc:
            return None, f"invalid time_begin: {exc}"

    return (
        {
            "db_title": title,
            "field": field,
            "value": canonical_val,
            "confidence": confidence,
            "source": str(raw.get("source") or "external").strip(),
            "evidence_url": evidence_url or "",
            "evidence_quote": str(raw.get("evidence_quote") or "").replace("\n", " ").strip(),
            "checked_at": str(raw.get("checked_at") or dt.date.today().isoformat()).strip(),
        },
        "",
    )


def time_specificity(tb: str | None) -> int:
    """Rank time_begin specificity: 0=empty/invalid/2099, 1=YYYY-12-31, 2=YYYY-MM-31, 3=YYYY-MM-DD, 4=30h full."""
    raw = (tb or "").strip()
    if not raw:
        return 0
    status, d = classify_db_time_begin(raw)
    if status in ("invalid-format", "invalid-date"):
        # Catch YYYY-MM-31 for 30-day months like 2027-04-31
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])-31", raw):
            if raw.startswith("2099-"):
                return 0
            return 1 if raw.endswith("-12-31") else 2
        return 0
    if status == "placeholder-date" and d is not None:
        if d.year >= 2099:
            return 0
        return 1 if d.month == 12 else 2
    if status == "date-only":
        return 3
    if status == "full":
        return 4
    return 0


def ingest_findings(
    raw_findings: list[dict[str, Any]],
    live_by_title: dict[str, dict[str, Any]],
    *,
    min_confidence: str = "high",
    require_evidence_url: bool = True,
) -> dict[str, Any]:
    min_rank = CONFIDENCE_RANK[min_confidence]
    review_rows: list[dict[str, str]] = []
    valid_by_key: dict[tuple[str, str], list[dict[str, str]]] = {}
    already_satisfied = 0

    for raw in raw_findings:
        clean, err = normalize_and_validate_finding(raw)
        if err or clean is None:
            review_rows.append(
                {
                    "reason": f"validation_error: {err}",
                    "db_title": str(raw.get("db_title") or raw.get("title") or ""),
                    "field": str(raw.get("field") or ""),
                    "db_value": "",
                    "proposed_value": str(raw.get("value") or ""),
                    "confidence": str(raw.get("confidence") or ""),
                    "source": str(raw.get("source") or ""),
                    "evidence_url": str(raw.get("evidence_url") or ""),
                    "evidence_quote": str(raw.get("evidence_quote") or ""),
                    "checked_at": str(raw.get("checked_at") or ""),
                }
            )
            continue

        key = (clean["db_title"], clean["field"])
        valid_by_key.setdefault(key, []).append(clean)

    plan_by_title: dict[str, dict[str, Any]] = {}

    for (title, field), group in sorted(valid_by_key.items()):
        distinct_vals = sorted({g["value"] for g in group})
        rep = max(group, key=lambda g: CONFIDENCE_RANK[g["confidence"]])
        live = live_by_title.get(title)

        if live is None:
            review_rows.append(
                {
                    "reason": "title_not_in_db",
                    "db_title": title,
                    "field": field,
                    "db_value": "",
                    "proposed_value": " | ".join(distinct_vals),
                    "confidence": rep["confidence"],
                    "source": rep["source"],
                    "evidence_url": rep["evidence_url"],
                    "evidence_quote": rep["evidence_quote"],
                    "checked_at": rep["checked_at"],
                }
            )
            continue

        db_val_raw = live.get(field)
        db_val_str = "" if db_val_raw is None else str(db_val_raw).strip()

        if len(distinct_vals) > 1:
            review_rows.append(
                {
                    "reason": f"multi_finding_conflict ({len(distinct_vals)} values)",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": " | ".join(distinct_vals),
                    "confidence": rep["confidence"],
                    "source": ",".join(sorted({g["source"] for g in group})),
                    "evidence_url": rep["evidence_url"],
                    "evidence_quote": rep["evidence_quote"],
                    "checked_at": rep["checked_at"],
                }
            )
            continue

        proposed = distinct_vals[0]
        if db_val_str == proposed:
            already_satisfied += 1
            continue

        if CONFIDENCE_RANK[rep["confidence"]] < min_rank:
            review_rows.append(
                {
                    "reason": f"below_min_confidence ({rep['confidence']} < {min_confidence})",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": proposed,
                    "confidence": rep["confidence"],
                    "source": rep["source"],
                    "evidence_url": rep["evidence_url"],
                    "evidence_quote": rep["evidence_quote"],
                    "checked_at": rep["checked_at"],
                }
            )
            continue

        if require_evidence_url and not rep["evidence_url"]:
            review_rows.append(
                {
                    "reason": "missing_evidence_url",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": proposed,
                    "confidence": rep["confidence"],
                    "source": rep["source"],
                    "evidence_url": "",
                    "evidence_quote": rep["evidence_quote"],
                    "checked_at": rep["checked_at"],
                }
            )
            continue

        # Enforce MOV/OVA scope for web / web_note / disc_release
        if field in ("web", "web_note", "disc_release"):
            atype = (live.get("atype") or "").strip().upper()
            if atype not in ("MOV", "OVA", "OAD"):
                review_rows.append(
                    {
                        "reason": f"policy_skip: {field} is only tracked for MOV/OVA rows (got {atype})",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": proposed,
                        "confidence": rep["confidence"],
                        "source": rep["source"],
                        "evidence_url": rep["evidence_url"],
                        "evidence_quote": rep["evidence_quote"],
                        "checked_at": rep["checked_at"],
                    }
                )
                continue

        # Enforce stream_platform exclusivity policy: no platform tag on regular non-binge TV
        if field == "stream_platform":
            atype = (live.get("atype") or "").strip().upper()
            rm = (live.get("release_mode") or "").strip().lower()
            proposed_rm = ""
            if (title, "release_mode") in valid_by_key:
                rms = {g["value"] for g in valid_by_key[(title, "release_mode")]}
                if len(rms) == 1:
                    proposed_rm = next(iter(rms))
            if atype == "TVA" and rm != "binge" and proposed_rm != "binge":
                review_rows.append(
                    {
                        "reason": "policy_skip: stream_platform only allowed on WEB or binge TVA",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": proposed,
                        "confidence": rep["confidence"],
                        "source": rep["source"],
                        "evidence_url": rep["evidence_url"],
                        "evidence_quote": rep["evidence_quote"],
                        "checked_at": rep["checked_at"],
                    }
                )
                continue

        # Check empty-column / time-upgrade guard
        if field == "time_begin":
            old_spec = time_specificity(db_val_str)
            new_spec = time_specificity(proposed)
            if old_spec >= 4 or new_spec <= old_spec:
                review_rows.append(
                    {
                        "reason": f"time_conflict_or_not_more_specific (old_rank={old_spec}, new_rank={new_spec})",
                        "db_title": title,
                        "field": field,
                        "db_value": db_val_str,
                        "proposed_value": proposed,
                        "confidence": rep["confidence"],
                        "source": rep["source"],
                        "evidence_url": rep["evidence_url"],
                        "evidence_quote": rep["evidence_quote"],
                        "checked_at": rep["checked_at"],
                    }
                )
                continue
        elif db_val_str:
            review_rows.append(
                {
                    "reason": "db_already_has_different_value",
                    "db_title": title,
                    "field": field,
                    "db_value": db_val_str,
                    "proposed_value": proposed,
                    "confidence": rep["confidence"],
                    "source": rep["source"],
                    "evidence_url": rep["evidence_url"],
                    "evidence_quote": rep["evidence_quote"],
                    "checked_at": rep["checked_at"],
                }
            )
            continue

        plan_row = plan_by_title.setdefault(
            title,
            {
                "db_title": title,
                "old_time_begin": str(live.get("time_begin") or ""),
                "_ev": [],
            },
        )
        plan_row[PLAN_COLUMN_MAP[field]] = proposed
        ev_piece = f"{field}[{rep['source']}]:{rep['evidence_url'] or rep['evidence_quote']}"
        plan_row["_ev"].append(ev_piece)

    plan_rows: list[dict[str, str]] = []
    for title in sorted(plan_by_title.keys()):
        raw_row = plan_by_title[title]
        row = {col: "" for col in UPDATE_PLAN_FIELDS}
        for col in UPDATE_PLAN_FIELDS:
            if col in raw_row:
                row[col] = str(raw_row[col])
        row["evidence"] = " | ".join(raw_row["_ev"])
        plan_rows.append(row)

    return {
        "plan_rows": plan_rows,
        "review_rows": review_rows,
        "already_satisfied": already_satisfied,
    }


def fetch_live_rows(env_path: Path, titles: list[str]) -> dict[str, dict[str, Any]]:
    if not titles:
        return {}
    cols = [
        "title",
        "atype",
        "time_begin",
        "title_chi",
        "official_site",
        "official_twi",
        "episode",
        "cour_type::text",
        "release_mode::text",
        "broadcast_slot",
        "stream_platform",
        "broadcast_note",
        "bgm_id",
        "syoboi_tid",
        "web",
        "web_note",
        "disc_release",
    ]
    col_names = [c.split("::")[0] for c in cols]
    out: dict[str, dict[str, Any]] = {}
    with connect_db(env_path, read_only=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM public.anime_list WHERE title = ANY(%s)",
                (sorted(set(titles)),),
            )
            for rec in cur.fetchall():
                out[rec[0]] = dict(zip(col_names, rec))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate external crawler findings (Dot/Cue) and build apply_plan TSVs."
    )
    parser.add_argument("inputs", nargs="+", type=Path, help="Input JSON/JSONL/Markdown/TSV finding file(s)")
    parser.add_argument("--env", type=Path, default=Path("env.txt"))
    parser.add_argument("--out", type=Path, default=Path("work/external_update_plan.tsv"))
    parser.add_argument("--review-out", type=Path, default=Path("work/external_review.tsv"))
    parser.add_argument(
        "--min-confidence",
        choices=["high", "medium", "low"],
        default="high",
        help="Minimum confidence level eligible for the ready update plan (default: high)",
    )
    parser.add_argument(
        "--allow-missing-url",
        action="store_true",
        help="Allow findings without evidence_url into the ready update plan",
    )
    args = parser.parse_args()

    raw_findings = load_findings(args.inputs)
    titles = [str(r.get("db_title") or r.get("title") or "").strip() for r in raw_findings]
    titles = [t for t in titles if t]
    live_by_title = fetch_live_rows(args.env, titles)

    result = ingest_findings(
        raw_findings,
        live_by_title,
        min_confidence=args.min_confidence,
        require_evidence_url=not args.allow_missing_url,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=UPDATE_PLAN_FIELDS, delimiter="\t")
        w.writeheader()
        w.writerows(result["plan_rows"])

    args.review_out.parent.mkdir(parents=True, exist_ok=True)
    with args.review_out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW_FIELDS, delimiter="\t")
        w.writeheader()
        w.writerows(result["review_rows"])

    print(
        f"Ingested {len(raw_findings)} findings -> "
        f"ready={len(result['plan_rows'])} rows ({args.out}), "
        f"review={len(result['review_rows'])} items ({args.review_out}), "
        f"already_satisfied={result['already_satisfied']}"
    )


if __name__ == "__main__":
    main()
