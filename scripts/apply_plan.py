#!/usr/bin/env python3
"""Stage 2: Guarded executor that applies reviewed TSV plans to public.anime_list.

- Reads DB connection from env.txt / PG* env vars.
- Dry-run by default (read-only live simulation against PostgreSQL); pass --run to commit.
- Guarded updates: WHERE title=%(t)s AND time_begin IN (%(tb)s, %(atb)s, %(ntb)s)
- Empty-column guard for text/metadata fills: (col IS NULL OR col = '')
- Old-value guard for format normalizations: col = %(old_v)s
- Always updates text/metadata columns BEFORE time_begin so guards remain valid.
- Optional guarded duplicate deletion (--delete-plan) requiring --backup-json + --confirm-delete.
- Idempotent; runs post-commit row verification when --run is passed.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db_config import connect_db  # noqa: E402
from export_schedule import export_site  # noqa: E402

EMPTY_GUARDED_COLUMNS: list[tuple[str, str, str]] = [
    ("title_chi", "new_title_chi", "text"),
    ("title_eng", "new_title_eng", "text"),
    ("official_site", "new_official_site", "text"),
    ("official_twi", "new_official_twi", "text"),
    ("atype", "new_atype", "text"),
    ("source", "new_source", "text"),
    ("studio", "new_studio", "text"),
    ("week", "new_week", "int"),
    ("episode", "new_episode", "int"),
    ("duration", "new_duration", "int"),
    ("comm", "new_comm", "text"),
    ("cour_type", "new_cour_type", "enum"),
    ("release_mode", "new_release_mode", "enum"),
    ("broadcast_slot", "new_broadcast_slot", "text"),
    ("stream_platform", "new_stream_platform", "text"),
    ("broadcast_note", "new_broadcast_note", "text"),
    ("bgm_id", "new_bgm_id", "int"),
    ("syoboi_tid", "new_syoboi_tid", "int"),
    ("web", "new_web", "date"),
    ("web_note", "new_web_note", "text"),
    ("disc_release", "new_disc_release", "date"),
]

REPLACE_GUARDED_COLUMNS: list[tuple[str, str, str, str]] = [
    ("official_site", "old_official_site", "replace_official_site", "text"),
    ("official_twi", "old_official_twi", "replace_official_twi", "text"),
    ("atype", "old_atype", "replace_atype", "text"),
    ("stream_platform", "old_stream_platform", "replace_stream_platform", "text"),
    ("broadcast_note", "old_broadcast_note", "replace_broadcast_note", "text"),
    ("episode", "old_episode", "replace_episode", "int"),
    ("web", "old_web", "replace_web", "date"),
    ("disc_release", "old_disc_release", "replace_disc_release", "date"),
]

INSERT_COLUMNS: list[tuple[str, str]] = [
    ("title", "text"),
    ("title_chi", "text"),
    ("atype", "text"),
    ("time_begin", "text"),
    ("episode", "int"),
    ("official_site", "text"),
    ("official_twi", "text"),
    ("broadcast_slot", "text"),
    ("stream_platform", "text"),
    ("cour_type", "enum"),
    ("release_mode", "enum"),
    ("broadcast_note", "text"),
    ("web_note", "text"),
    ("bgm_id", "int"),
    ("syoboi_tid", "int"),
    ("comm", "text"),
]

ALL_VERIFY_COLS = [
    "time_begin",
    "title_chi",
    "title_eng",
    "official_site",
    "official_twi",
    "atype",
    "source",
    "studio",
    "week",
    "episode",
    "duration",
    "comm",
    "cour_type",
    "release_mode",
    "broadcast_slot",
    "stream_platform",
    "broadcast_note",
    "bgm_id",
    "syoboi_tid",
    "web",
    "web_note",
    "disc_release",
]


def load_plan_rows(plan_path: Path) -> list[dict[str, str]]:
    with plan_path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def load_backup_titles(backup_json: Path) -> set[str]:
    data = json.loads(backup_json.read_text(encoding="utf-8"))
    titles: set[str] = set()
    for item in data:
        if isinstance(item, dict):
            t = item.get("delete_title") or (item.get("row") or {}).get("title")
            if t:
                titles.add(str(t))
    return titles


def parse_proposal_id_tokens(raw: str | None) -> tuple[dict[str, list[str]], list[str]]:
    """Parse comma/whitespace-separated 'field:uuid' or 'uuid' tokens."""
    by_field: dict[str, list[str]] = {}
    unscoped: list[str] = []
    if not raw:
        return by_field, unscoped
    for token in raw.replace(";", ",").replace(" ", ",").split(","):
        tok = token.strip()
        if not tok:
            continue
        if ":" in tok:
            field_part, pid = tok.split(":", 1)
            field_name = field_part.strip()
            pid = pid.strip()
            if field_name and pid:
                by_field.setdefault(field_name, []).append(pid)
        else:
            unscoped.append(tok)
    return by_field, unscoped


def _normalize_db_scalar(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, dt.date):
        return val.isoformat()
    return str(val).strip()


def sync_anime_proposals_status(
    cur: Any,
    *,
    approved_ids: list[str] | None = None,
    rejected_ids: list[str] | None = None,
    superseded_ids: list[str] | None = None,
    decision_notes: dict[str, str] | None = None,
    applied_fields_by_title: dict[str, dict[str, str]] | None = None,
    inserted_titles: list[str] | None = None,
    default_note: str | None = None,
) -> dict[str, int]:
    """Update feed_manager.anime_proposals statuses after apply_plan commits."""
    cur.execute("SELECT to_regclass('feed_manager.anime_proposals')")
    reg = cur.fetchone()
    if not reg or reg[0] is None:
        return {}

    summary = {"approved": 0, "rejected": 0, "superseded": 0}
    notes_map = decision_notes or {}

    def apply_status(ids: list[str], target_status: str) -> None:
        unique_ids = list(dict.fromkeys(i.strip() for i in ids if i and i.strip()))
        if not unique_ids:
            return
        for pid in unique_ids:
            note = notes_map.get(pid) or default_note or ""
            cur.execute(
                """
                UPDATE feed_manager.anime_proposals
                SET status = %(status)s,
                    reviewed_at = now(),
                    review_note = COALESCE(NULLIF(%(note)s, ''), review_note)
                WHERE id = %(id)s::uuid
                  AND status = 'pending'
                """,
                {"id": pid, "status": target_status, "note": note},
            )
            summary[target_status] += max(0, cur.rowcount)

    # Order matters: explicit rejected/superseded first, then approved
    apply_status(rejected_ids or [], "rejected")
    apply_status(superseded_ids or [], "superseded")
    apply_status(approved_ids or [], "approved")

    for title, field_map in (applied_fields_by_title or {}).items():
        for field_name, applied_val in field_map.items():
            cur.execute(
                """
                UPDATE feed_manager.anime_proposals
                SET status = CASE
                        WHEN COALESCE(btrim(proposed_value), '') = %(applied_val)s THEN 'approved'
                        ELSE 'superseded'
                    END,
                    reviewed_at = now(),
                    review_note = COALESCE(NULLIF(%(note)s, ''), review_note)
                WHERE status = 'pending'
                  AND action = 'update'
                  AND matched_anime_title = %(title)s
                  AND field_name = %(field_name)s
                RETURNING status
                """,
                {
                    "title": title,
                    "field_name": field_name,
                    "applied_val": applied_val.strip(),
                    "note": default_note or "",
                },
            )
            for rec in cur.fetchall():
                st = rec[0]
                if st in summary:
                    summary[st] += 1

    unique_inserts = list(dict.fromkeys(t for t in (inserted_titles or []) if t))
    if unique_inserts:
        cur.execute(
            """
            UPDATE feed_manager.anime_proposals
            SET status = 'approved',
                reviewed_at = now(),
                review_note = COALESCE(NULLIF(%(note)s, ''), review_note)
            WHERE status = 'pending'
              AND action = 'insert'
              AND target_title = ANY(%(titles)s)
            """,
            {"titles": unique_inserts, "note": default_note or ""},
        )
        summary["approved"] += max(0, cur.rowcount)

    return summary


def apply_proposal_decisions(
    decisions_path: Path | None,
    env_path: Path,
    *,
    reject_ids: list[str] | None = None,
    supersede_ids: list[str] | None = None,
    approve_ids: list[str] | None = None,
    run: bool = False,
) -> dict[str, int]:
    approved: list[str] = list(approve_ids or [])
    rejected: list[str] = list(reject_ids or [])
    superseded: list[str] = list(supersede_ids or [])
    notes: dict[str, str] = {}

    if decisions_path is not None:
        for row in load_plan_rows(decisions_path):
            raw_ids = (row.get("proposal_id") or row.get("proposal_ids") or "").strip()
            status = (row.get("status") or row.get("resolution") or "").strip().lower()
            note = (row.get("review_note") or row.get("reason") or "").strip()
            _, ids = parse_proposal_id_tokens(raw_ids)
            for pid in ids:
                if note:
                    notes[pid] = note
                if status == "approved":
                    approved.append(pid)
                elif status == "rejected":
                    rejected.append(pid)
                elif status == "superseded":
                    superseded.append(pid)

    if not (approved or rejected or superseded):
        return {}

    if not run:
        print(
            f"[DRY-RUN PROPOSAL DECISIONS] approve={len(approved)}, "
            f"reject={len(rejected)}, supersede={len(superseded)}"
        )
        return {"approved": len(approved), "rejected": len(rejected), "superseded": len(superseded)}

    with connect_db(env_path, read_only=False) as conn:
        with conn.cursor() as cur:
            res = sync_anime_proposals_status(
                cur,
                approved_ids=approved,
                rejected_ids=rejected,
                superseded_ids=superseded,
                decision_notes=notes,
            )
        conn.commit()
    print(f"COMMITTED PROPOSAL DECISIONS: {res}")
    return res


def apply_plan(
    plan_path: Path,
    env_path: Path,
    *,
    run: bool = False,
    max_preview: int = 40,
    reconcile_proposals: bool = False,
) -> dict[str, Any]:
    rows = load_plan_rows(plan_path)
    counts: dict[str, int] = {col: 0 for col, _, _ in EMPTY_GUARDED_COLUMNS}
    for col, _, _, _ in REPLACE_GUARDED_COLUMNS:
        counts[f"replace_{col}"] = 0
    counts["time_begin"] = 0

    skipped: list[tuple[str, str, str, int]] = []
    proposal_sync: dict[str, int] = {}
    planned_ops = 0
    previewed = 0

    def emit_preview(line: str) -> None:
        nonlocal previewed
        if max_preview <= 0 or previewed < max_preview:
            print(line)
        previewed += 1

    with connect_db(env_path, read_only=not run) as conn:
        with conn.cursor() as cur:
            # In dry-run mode, fetch affected rows in one batch for accurate live simulation
            live_by_title: dict[str, dict[str, Any]] = {}
            if not run and rows:
                titles = [r["db_title"] for r in rows]
                col_sql = ", ".join(ALL_VERIFY_COLS)
                cur.execute(
                    f"SELECT title, {col_sql} FROM anime_list WHERE title = ANY(%s)",
                    (titles,),
                )
                for rec in cur.fetchall():
                    live_by_title[rec[0]] = {
                        c: rec[i + 1] for i, c in enumerate(ALL_VERIFY_COLS)
                    }

            if run:
                # Batch by column in strict order (empty-guarded -> replace-guarded -> time_begin)
                # using psycopg executemany(..., returning=True) so statements are pipelined while
                # preserving exact per-row rowcount & skip reporting.
                guards = "title = %(t)s AND time_begin IN (%(tb)s, %(atb)s, %(ntb)s)"
                empty_batches: dict[str, tuple[str, list[tuple[str, str, dict[str, Any]]]]] = {}
                replace_batches: dict[str, tuple[str, list[tuple[str, str, dict[str, Any]]]]] = {}
                time_batch: list[tuple[str, str, dict[str, Any]]] = []

                for row in rows:
                    title = row["db_title"]
                    old_tb = row["old_time_begin"]
                    alt_tb = (row.get("alt_time_begin") or "").strip() or old_tb
                    new_tb = (row.get("new_time_begin") or "").strip()
                    base_params = {
                        "t": title,
                        "tb": old_tb,
                        "atb": alt_tb,
                        "ntb": new_tb or old_tb,
                    }

                    for col, field, col_type in EMPTY_GUARDED_COLUMNS:
                        val = (row.get(field) or "").strip()
                        if not val:
                            continue
                        planned_ops += 1
                        typed_val: Any = int(val) if col_type == "int" else val
                        empty_guard = (
                            f"{col} IS NULL"
                            if col_type in ("int", "enum", "date")
                            else f"({col} IS NULL OR {col} = '')"
                        )
                        sql = f"UPDATE anime_list SET {col} = %(v)s WHERE {guards} AND {empty_guard}"
                        empty_batches.setdefault(col, (sql, []))[1].append(
                            (title, val, dict(base_params, v=typed_val))
                        )

                    for col, old_field, rep_field, col_type in REPLACE_GUARDED_COLUMNS:
                        new_val = (row.get(rep_field) or "").strip()
                        if not new_val:
                            continue
                        old_val = (row.get(old_field) or "").strip()
                        if not old_val:
                            raise ValueError(
                                f"replace_{col} for {title!r} requires non-empty old_{col} guard"
                            )
                        planned_ops += 1
                        key = f"replace_{col}"
                        if col_type == "int":
                            target_val: Any = None if new_val == "__NULL__" else int(new_val)
                            old_typed: Any = int(old_val)
                            sql = f"UPDATE anime_list SET {col} = %(v)s WHERE {guards} AND {col} = %(old_v)s"
                        elif col_type == "date":
                            target_val = None if new_val == "__NULL__" else new_val
                            old_typed = old_val
                            sql = f"UPDATE anime_list SET {col} = %(v)s WHERE {guards} AND {col} = %(old_v)s::date"
                        else:
                            target_val = None if new_val == "__NULL__" else new_val
                            old_typed = old_val
                            sql = f"UPDATE anime_list SET {col} = %(v)s WHERE {guards} AND btrim({col}) = %(old_v)s"
                        replace_batches.setdefault(key, (sql, []))[1].append(
                            (title, f"{old_val} -> {target_val}", dict(base_params, v=target_val, old_v=old_typed))
                        )

                    if new_tb:
                        planned_ops += 1
                        time_batch.append((title, new_tb, dict(base_params, v=new_tb)))

                def run_batch(key: str, sql: str, batch: list[tuple[str, str, dict[str, Any]]]) -> None:
                    if not batch:
                        return
                    cur.executemany(sql, [p for _, _, p in batch], returning=True)
                    first_rc = cur.rowcount
                    if len(batch) > 1 and first_rc == len(batch):
                        # psycopg 3.1 reports aggregate batch rowcount on the first result set
                        counts[key] += first_rc
                        return
                    for idx, (title, label, _) in enumerate(batch):
                        if idx > 0:
                            cur.nextset()
                        if cur.rowcount == 1:
                            counts[key] += 1
                        else:
                            skipped.append((title, key, label, cur.rowcount))

                for col, _, _ in EMPTY_GUARDED_COLUMNS:
                    if col in empty_batches:
                        sql, batch = empty_batches[col]
                        run_batch(col, sql, batch)
                for col, _, _, _ in REPLACE_GUARDED_COLUMNS:
                    key = f"replace_{col}"
                    if key in replace_batches:
                        sql, batch = replace_batches[key]
                        run_batch(key, sql, batch)
                run_batch("time_begin", f"UPDATE anime_list SET time_begin = %(v)s WHERE {guards}", time_batch)

                conn.commit()
                active_counts = {k: v for k, v in counts.items() if v}
                print(f"COMMITTED ({plan_path.name}): {active_counts} (planned ops={planned_ops})")
                mismatches = 0
                col_sql = ", ".join(ALL_VERIFY_COLS)
                verified_by_title: dict[str, dict[str, Any]] = {}
                if rows:
                    cur.execute(
                        f"SELECT title, {col_sql} FROM anime_list WHERE title = ANY(%s)",
                        ([r["db_title"] for r in rows],),
                    )
                    for rec in cur.fetchall():
                        verified_by_title[rec[0]] = {
                            c: rec[i + 1] for i, c in enumerate(ALL_VERIFY_COLS)
                        }
                for row in rows:
                    title = row["db_title"]
                    expected_tb = (row.get("new_time_begin") or "").strip() or row["old_time_begin"]
                    db_map = verified_by_title.get(title)
                    if db_map is None:
                        print(f"!! VERIFY MISSING: {title}")
                        mismatches += 1
                        continue
                    if expected_tb and db_map["time_begin"] != expected_tb:
                        print(
                            f"!! VERIFY MISMATCH time_begin for {title}: "
                            f"got={db_map['time_begin']!r}, want={expected_tb!r}"
                        )
                        mismatches += 1
                    for col, field, col_type in EMPTY_GUARDED_COLUMNS:
                        want = (row.get(field) or "").strip()
                        is_empty = (
                            db_map[col] is None
                            if col_type in ("int", "enum", "date")
                            else not (db_map[col] or "").strip()
                        )
                        if want and is_empty:
                            print(f"!! VERIFY EMPTY {col} for {title}: want={want!r}")
                            mismatches += 1
                    for col, _, rep_field, col_type in REPLACE_GUARDED_COLUMNS:
                        want = (row.get(rep_field) or "").strip()
                        if want == "__NULL__":
                            is_non_null = db_map[col] is not None if col_type in ("int", "date") else bool((db_map[col] or "").strip())
                            if is_non_null:
                                print(
                                    f"!! VERIFY NOT-NULL {col} for {title}: "
                                    f"got={db_map[col]!r}, want=NULL"
                                )
                                mismatches += 1
                        elif want:
                            matched = (
                                db_map[col] == int(want)
                                if col_type == "int"
                                else (
                                    str(db_map[col] or "") == want
                                    if col_type == "date"
                                    else (db_map[col] or "").strip() == want
                                )
                            )
                            if not matched:
                                print(
                                    f"!! VERIFY MISMATCH {col} for {title}: "
                                    f"got={db_map[col]!r}, want={want!r}"
                                )
                                mismatches += 1
                print(f"VERIFIED {len(rows)} plan rows: mismatches={mismatches}")
                proposal_sync: dict[str, int] = {}
                if reconcile_proposals and rows:
                    approved_ids: list[str] = []
                    superseded_ids: list[str] = []
                    applied_fields_by_title: dict[str, dict[str, str]] = {}
                    for row in rows:
                        title = row["db_title"]
                        db_map = verified_by_title.get(title)
                        if db_map is None:
                            continue
                        by_field, unscoped = parse_proposal_id_tokens(row.get("proposal_ids"))
                        _, sup_unscoped = parse_proposal_id_tokens(row.get("superseded_proposal_ids"))
                        superseded_ids.extend(sup_unscoped)

                        row_matched_fields: set[str] = set()
                        new_tb = (row.get("new_time_begin") or "").strip()
                        if new_tb and _normalize_db_scalar(db_map.get("time_begin")) == new_tb:
                            row_matched_fields.add("time_begin")
                            applied_fields_by_title.setdefault(title, {})["time_begin"] = new_tb
                        for col, field, _ in EMPTY_GUARDED_COLUMNS:
                            want = (row.get(field) or "").strip()
                            if want and _normalize_db_scalar(db_map.get(col)) == want:
                                row_matched_fields.add(col)
                                applied_fields_by_title.setdefault(title, {})[col] = want
                        for col, _, rep_field, _ in REPLACE_GUARDED_COLUMNS:
                            want = (row.get(rep_field) or "").strip()
                            if not want:
                                continue
                            expected = "" if want == "__NULL__" else want
                            if _normalize_db_scalar(db_map.get(col)) == expected:
                                row_matched_fields.add(col)
                                applied_fields_by_title.setdefault(title, {})[col] = expected

                        for f_name, pids in by_field.items():
                            if f_name in row_matched_fields:
                                approved_ids.extend(pids)
                        if row_matched_fields:
                            approved_ids.extend(unscoped)

                    if approved_ids or superseded_ids or applied_fields_by_title:
                        proposal_sync = sync_anime_proposals_status(
                            cur,
                            approved_ids=approved_ids,
                            superseded_ids=superseded_ids,
                            applied_fields_by_title=applied_fields_by_title,
                            default_note=f"applied via {plan_path.name}",
                        )
                        conn.commit()
                        if proposal_sync:
                            print(f"SYNCED anime_proposals: {proposal_sync}")
            else:
                for row in rows:
                    title = row["db_title"]
                    old_tb = row["old_time_begin"]
                    alt_tb = (row.get("alt_time_begin") or "").strip() or old_tb
                    new_tb = (row.get("new_time_begin") or "").strip()
                    allowed_tbs = {old_tb, alt_tb, new_tb or old_tb}
                    live = live_by_title.get(title)

                    for col, field, col_type in EMPTY_GUARDED_COLUMNS:
                        val = (row.get(field) or "").strip()
                        if not val:
                            continue
                        planned_ops += 1
                        typed_val = int(val) if col_type == "int" else val
                        if live is None:
                            skipped.append((title, col, val, 0))
                        elif (live["time_begin"] or "") not in allowed_tbs:
                            skipped.append((title, f"{col}[tb-mismatch:{live['time_begin']}]", val, 0))
                        elif (
                            live[col] is not None
                            if col_type in ("int", "enum", "date")
                            else bool((live[col] or "").strip())
                        ):
                            skipped.append((title, f"{col}[non-empty]", val, 0))
                        else:
                            counts[col] += 1
                            emit_preview(f"[DRY-RUN {col}] {title} => {typed_val}")

                    for col, old_field, rep_field, col_type in REPLACE_GUARDED_COLUMNS:
                        new_val = (row.get(rep_field) or "").strip()
                        if not new_val:
                            continue
                        old_val = (row.get(old_field) or "").strip()
                        if not old_val:
                            raise ValueError(
                                f"replace_{col} for {title!r} requires non-empty old_{col} guard"
                            )
                        planned_ops += 1
                        key = f"replace_{col}"
                        old_matches = (
                            live is not None
                            and (
                                live[col] == int(old_val)
                                if col_type == "int"
                                else (
                                    str(live[col] or "") == old_val
                                    if col_type == "date"
                                    else (live[col] or "").strip() == old_val
                                )
                            )
                        )
                        if live is None:
                            skipped.append((title, key, new_val, 0))
                        elif (live["time_begin"] or "") not in allowed_tbs:
                            skipped.append((title, f"{key}[tb-mismatch:{live['time_begin']}]", new_val, 0))
                        elif not old_matches:
                            skipped.append((title, f"{key}[old-mismatch:{live[col]!r}]", new_val, 0))
                        else:
                            counts[key] += 1
                            emit_preview(f"[DRY-RUN {key}] {title}: {old_val!r} => {new_val!r}")

                    if new_tb:
                        planned_ops += 1
                        if live is None:
                            skipped.append((title, "time_begin", new_tb, 0))
                        elif (live["time_begin"] or "") not in allowed_tbs:
                            skipped.append((title, f"time_begin[tb-mismatch:{live['time_begin']}]", new_tb, 0))
                        else:
                            counts["time_begin"] += 1
                            emit_preview(f"[DRY-RUN time_begin] {title}: {old_tb!r} => {new_tb!r}")

                if max_preview > 0 and previewed > max_preview:
                    print(f"... ({previewed - max_preview} more preview lines omitted; pass --max-preview 0 for all)")
                active_counts = {k: v for k, v in counts.items() if v}
                print(
                    f"DRY-RUN ({plan_path.name}): would apply {sum(counts.values())}/{planned_ops} ops "
                    f"across {len(rows)} rows -> {active_counts} (skipped={len(skipped)})"
                )

    if skipped:
        print(f"!! 以下 {len(skipped)} 项未命中（可能已存在值/时间不匹配/已应用，请核对）:")
        for item in skipped[:20]:
            print("  ", item)
        if len(skipped) > 20:
            print(f"  ... ({len(skipped) - 20} more skipped items)")

    return {
        "counts": counts,
        "planned_ops": planned_ops,
        "skipped": skipped,
        "proposal_sync": proposal_sync,
    }


def apply_delete_plan(
    delete_plan_path: Path,
    env_path: Path,
    *,
    backup_json: Path | None = None,
    run: bool = False,
    confirm_delete: bool = False,
) -> dict[str, Any]:
    rows = load_plan_rows(delete_plan_path)
    if run and not confirm_delete:
        raise SystemExit("Refusing to DELETE without --confirm-delete alongside --run.")
    if run and (backup_json is None or not backup_json.exists()):
        raise SystemExit("Refusing to DELETE without an existing --backup-json file.")

    backed_up: set[str] = set()
    if backup_json is not None and backup_json.exists():
        backed_up = load_backup_titles(backup_json)

    missing_backup = [r["db_title"] for r in rows if r["db_title"] not in backed_up]
    if backup_json is not None and missing_backup:
        raise SystemExit(
            f"Backup JSON {backup_json} is missing {len(missing_backup)} delete targets: {missing_backup[:5]}"
        )

    deleted = 0
    skipped: list[tuple[str, str, int]] = []

    with connect_db(env_path, read_only=not run) as conn:
        with conn.cursor() as cur:
            for row in rows:
                title = row["db_title"]
                old_tb = row["old_time_begin"]
                keep_title = row.get("keep_title") or ""
                if run:
                    if old_tb:
                        cur.execute(
                            "DELETE FROM anime_list WHERE title = %(t)s AND time_begin = %(tb)s",
                            {"t": title, "tb": old_tb},
                        )
                    else:
                        cur.execute(
                            "DELETE FROM anime_list WHERE title = %(t)s AND (time_begin IS NULL OR time_begin = '')",
                            {"t": title},
                        )
                    if cur.rowcount == 1:
                        deleted += 1
                    else:
                        skipped.append((title, old_tb, cur.rowcount))
                else:
                    cur.execute(
                        "SELECT time_begin FROM anime_list WHERE title = %s",
                        (title,),
                    )
                    rec = cur.fetchone()
                    if rec and (rec[0] or "") == old_tb:
                        deleted += 1
                        b_tag = "backed-up" if title in backed_up else "NO-BACKUP"
                        print(f"[DRY-RUN DELETE] ({b_tag}) {title} ({old_tb})  --> keep: {keep_title}")
                    else:
                        got = rec[0] if rec else "<MISSING>"
                        skipped.append((title, f"want={old_tb!r}, got={got!r}", 0))

            if run:
                conn.commit()
                print(f"COMMITTED DELETES ({delete_plan_path.name}): deleted={deleted}/{len(rows)}")
                cur.execute(
                    "SELECT title FROM anime_list WHERE title = ANY(%s)",
                    ([r["db_title"] for r in rows],),
                )
                still_present = [r[0] for r in cur.fetchall()]
                print(f"VERIFIED DELETES: remaining={len(still_present)}")
                if still_present:
                    print("!! STILL PRESENT:", still_present)
            else:
                print(
                    f"DRY-RUN DELETE ({delete_plan_path.name}): would delete {deleted}/{len(rows)} rows "
                    f"(backup verified={len(backed_up)} rows, skipped={len(skipped)})"
                )

    if skipped:
        print(f"!! 以下 {len(skipped)} 行删除未命中:")
        for item in skipped:
            print("  ", item)

    return {"deleted": deleted, "planned": len(rows), "skipped": skipped}


def apply_insert_plan(
    insert_plan_path: Path,
    env_path: Path,
    *,
    run: bool = False,
    confirm_insert: bool = False,
    max_preview: int = 40,
    reconcile_proposals: bool = False,
) -> dict[str, Any]:
    rows = load_plan_rows(insert_plan_path)
    if run and not confirm_insert:
        raise SystemExit("Refusing to INSERT without --confirm-insert alongside --run.")

    inserted = 0
    skipped: list[tuple[str, str]] = []
    proposal_sync: dict[str, int] = {}
    previewed = 0

    def emit_preview(line: str) -> None:
        nonlocal previewed
        if max_preview <= 0 or previewed < max_preview:
            print(line)
        previewed += 1

    with connect_db(env_path, read_only=not run) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT title, bgm_id, syoboi_tid FROM anime_list")
            existing_titles: set[str] = set()
            existing_bgm: dict[int, str] = {}
            existing_syoboi: dict[int, str] = {}
            for t, bid, stid in cur.fetchall():
                existing_titles.add(t)
                if bid is not None:
                    existing_bgm[int(bid)] = t
                if stid is not None:
                    existing_syoboi[int(stid)] = t

            valid_records: list[dict[str, Any]] = []
            seen_batch_titles: set[str] = set()
            for row in rows:
                title = (row.get("title") or "").strip()
                if not title:
                    skipped.append(("<EMPTY>", "missing title"))
                    continue
                if title in existing_titles:
                    skipped.append((title, "title already exists in DB"))
                    continue
                if title in seen_batch_titles:
                    skipped.append((title, "duplicate title in insert plan"))
                    continue

                rec: dict[str, Any] = {}
                bad_int = False
                for col, col_type in INSERT_COLUMNS:
                    raw = (row.get(col) or "").strip()
                    if not raw:
                        rec[col] = None
                    elif col_type == "int":
                        try:
                            rec[col] = int(raw)
                        except ValueError:
                            skipped.append((title, f"invalid int for {col}: {raw!r}"))
                            bad_int = True
                            break
                    else:
                        rec[col] = raw
                if bad_int:
                    continue

                if not rec["atype"]:
                    rec["atype"] = "TVA"
                if not rec["time_begin"]:
                    rec["time_begin"] = "2099-12-31"

                if rec["bgm_id"] is not None and rec["bgm_id"] in existing_bgm:
                    skipped.append((title, f"bgm_id={rec['bgm_id']} already on {existing_bgm[rec['bgm_id']]!r}"))
                    continue
                if rec["syoboi_tid"] is not None and rec["syoboi_tid"] in existing_syoboi:
                    skipped.append(
                        (title, f"syoboi_tid={rec['syoboi_tid']} already on {existing_syoboi[rec['syoboi_tid']]!r}")
                    )
                    continue

                seen_batch_titles.add(title)
                valid_records.append(rec)

            if run:
                cols = [c for c, _ in INSERT_COLUMNS]
                col_sql = ", ".join(cols)
                val_sql = ", ".join(f"%({c})s" for c in cols)
                sql = f"INSERT INTO anime_list ({col_sql}) VALUES ({val_sql}) ON CONFLICT (title) DO NOTHING"
                for rec in valid_records:
                    cur.execute(sql, rec)
                    if cur.rowcount == 1:
                        inserted += 1
                    else:
                        skipped.append((rec["title"], "conflict on insert"))
                conn.commit()
                print(f"COMMITTED INSERTS ({insert_plan_path.name}): inserted={inserted}/{len(rows)}")
                if valid_records:
                    cur.execute(
                        "SELECT title FROM anime_list WHERE title = ANY(%s)",
                        ([r["title"] for r in valid_records],),
                    )
                    present = {r[0] for r in cur.fetchall()}
                    missing = [r["title"] for r in valid_records if r["title"] not in present]
                    print(f"VERIFIED INSERTS: present={len(present)}/{len(valid_records)}, missing={len(missing)}")
                    if reconcile_proposals and present:
                        ins_approved: list[str] = []
                        ins_superseded: list[str] = []
                        for row in rows:
                            t = (row.get("title") or "").strip()
                            if t in present:
                                by_field, unscoped = parse_proposal_id_tokens(row.get("proposal_ids"))
                                ins_approved.extend(unscoped)
                                for pids in by_field.values():
                                    ins_approved.extend(pids)
                                _, sup_ids = parse_proposal_id_tokens(row.get("superseded_proposal_ids"))
                                ins_superseded.extend(sup_ids)
                        proposal_sync = sync_anime_proposals_status(
                            cur,
                            approved_ids=ins_approved,
                            superseded_ids=ins_superseded,
                            inserted_titles=sorted(present),
                            default_note=f"inserted via {insert_plan_path.name}",
                        )
                        conn.commit()
                        if proposal_sync:
                            print(f"SYNCED insert anime_proposals: {proposal_sync}")
            else:
                for rec in valid_records:
                    inserted += 1
                    emit_preview(
                        f"[DRY-RUN INSERT] {rec['atype']:3} | {rec['time_begin']:19} | {rec['title']}"
                        f" ({rec['title_chi'] or '—'}) [bgm={rec['bgm_id'] or ''}, sy={rec['syoboi_tid'] or ''}]"
                    )
                if max_preview > 0 and previewed > max_preview:
                    print(f"... ({previewed - max_preview} more preview lines omitted; pass --max-preview 0 for all)")
                print(
                    f"DRY-RUN INSERT ({insert_plan_path.name}): would insert {inserted}/{len(rows)} rows "
                    f"(skipped={len(skipped)})"
                )

    if skipped:
        print(f"!! 以下 {len(skipped)} 行新增跳过:")
        for item in skipped[:20]:
            print("  ", item)
        if len(skipped) > 20:
            print(f"  ... ({len(skipped) - 20} more skipped items)")

    return {"inserted": inserted, "planned": len(rows), "skipped": skipped, "proposal_sync": proposal_sync}


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply reviewed plan TSVs to public.anime_list.")
    parser.add_argument("--plan", type=Path, default=None, help="Update plan TSV path")
    parser.add_argument("--insert-plan", type=Path, default=None, help="New entries insert plan TSV path")
    parser.add_argument("--delete-plan", type=Path, default=None, help="Duplicate delete plan TSV path")
    parser.add_argument("--backup-json", type=Path, default=None, help="Pre-delete row snapshot JSON")
    parser.add_argument("--env", type=Path, default=Path("env.txt"))
    parser.add_argument("--run", action="store_true", help="Commit changes to PostgreSQL (default: dry-run)")
    parser.add_argument(
        "--confirm-insert",
        action="store_true",
        help="Required with --run and --insert-plan to execute INSERT statements",
    )
    parser.add_argument(
        "--confirm-delete",
        action="store_true",
        help="Required with --run and --delete-plan to execute DELETE statements",
    )
    parser.add_argument(
        "--max-preview",
        type=int,
        default=40,
        help="Max dry-run preview lines per plan (0 for unlimited)",
    )
    parser.add_argument(
        "--proposal-decisions",
        type=Path,
        default=None,
        help="Optional TSV with columns (proposal_id, status=approved|rejected|superseded, review_note)",
    )
    parser.add_argument(
        "--reject-proposals",
        nargs="*",
        default=[],
        help="Explicit proposal UUIDs to mark status='rejected' when --run is passed",
    )
    parser.add_argument(
        "--supersede-proposals",
        nargs="*",
        default=[],
        help="Explicit proposal UUIDs to mark status='superseded' when --run is passed",
    )
    parser.add_argument(
        "--no-sync-proposals",
        action="store_true",
        help="Skip writing back feed_manager.anime_proposals statuses after --run",
    )
    parser.add_argument(
        "--site-dir",
        type=Path,
        default=Path("site"),
        help="Lunet site directory for refreshing watchlist.json after --run",
    )
    parser.add_argument(
        "--refresh-watchlist",
        action="store_true",
        help="Always re-export site/watchlist.json after --run even if 0 DB mutations occurred",
    )
    parser.add_argument(
        "--no-refresh-watchlist",
        action="store_true",
        help="Do not automatically re-export site/watchlist.json after --run",
    )
    args = parser.parse_args()

    has_decision_ops = bool(
        args.proposal_decisions is not None or args.reject_proposals or args.supersede_proposals
    )
    if (
        args.plan is None
        and args.delete_plan is None
        and args.insert_plan is None
        and not has_decision_ops
    ):
        args.plan = Path("work/update_plan.tsv")

    mutations = 0
    if args.plan is not None:
        res = apply_plan(
            args.plan,
            args.env,
            run=args.run,
            max_preview=args.max_preview,
            reconcile_proposals=not args.no_sync_proposals,
        )
        mutations += sum(res["counts"].values())
    if args.insert_plan is not None:
        res = apply_insert_plan(
            args.insert_plan,
            args.env,
            run=args.run,
            confirm_insert=args.confirm_insert,
            max_preview=args.max_preview,
            reconcile_proposals=not args.no_sync_proposals,
        )
        mutations += res["inserted"]
    if args.delete_plan is not None:
        res = apply_delete_plan(
            args.delete_plan,
            args.env,
            backup_json=args.backup_json,
            run=args.run,
            confirm_delete=args.confirm_delete,
        )
        mutations += res["deleted"]
    if has_decision_ops:
        apply_proposal_decisions(
            args.proposal_decisions,
            args.env,
            reject_ids=args.reject_proposals,
            supersede_ids=args.supersede_proposals,
            run=args.run,
        )
    if (
        args.run
        and not args.no_refresh_watchlist
        and args.site_dir.exists()
        and (mutations > 0 or args.refresh_watchlist)
    ):
        export_site(args.env, args.site_dir)


if __name__ == "__main__":
    main()

