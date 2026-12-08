import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import apply_plan as ap  # noqa: E402
import collect_weekly_proposals as cwp  # noqa: E402
from discover_new import build_db_dedup_index  # noqa: E402


class ProposalSyncFakeCursor:
    def __init__(self, rows_by_title: dict[str, dict], proposals: list[dict]) -> None:
        self.rows_by_title = rows_by_title
        self.proposals = proposals
        self.executed: list[tuple[str, object]] = []
        self._last_rows: list[tuple] = []
        self.rowcount = 0

    def __enter__(self) -> "ProposalSyncFakeCursor":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: object = None) -> None:
        self.executed.append((sql, params))
        sql_up = " ".join(sql.strip().upper().split())
        if "TO_REGCLASS('FEED_MANAGER.ANIME_PROPOSALS')" in sql_up:
            self._last_rows = [("feed_manager.anime_proposals",)]
            self.rowcount = 1
        elif sql_up.startswith("UPDATE ANIME_LIST SET"):
            title = params["t"]
            row = self.rows_by_title.get(title)
            if row is not None:
                for col in ("episode", "official_twi", "official_site", "time_begin"):
                    if f"SET {col.upper()} =" in sql_up:
                        row[col] = params["v"]
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif sql_up.startswith("SELECT TITLE, BGM_ID, SYOBOI_TID FROM ANIME_LIST"):
            self._last_rows = [(t, r.get("bgm_id"), r.get("syoboi_tid")) for t, r in self.rows_by_title.items()]
        elif sql_up.startswith("SELECT TITLE FROM ANIME_LIST"):
            titles = params[0]
            self._last_rows = [(t,) for t in titles if t in self.rows_by_title]
        elif sql_up.startswith("SELECT TITLE,"):
            titles = params[0]
            self._last_rows = [
                (t, *[self.rows_by_title[t].get(c) for c in ap.ALL_VERIFY_COLS])
                for t in titles
                if t in self.rows_by_title
            ]
        elif sql_up.startswith("INSERT INTO ANIME_LIST"):
            t = params["title"]
            if t not in self.rows_by_title:
                self.rows_by_title[t] = dict(params)
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif sql_up.startswith("UPDATE FEED_MANAGER.ANIME_PROPOSALS"):
            if "WHERE ID = %(ID)S::UUID" in sql_up:
                pid = params["id"]
                status = params["status"]
                changed = 0
                for p in self.proposals:
                    if p["id"] == pid and p["status"] == "pending":
                        p["status"] = status
                        if params.get("note"):
                            p["review_note"] = params["note"]
                        changed += 1
                self.rowcount = changed
            elif "MATCHED_ANIME_TITLE = %(TITLE)S" in sql_up:
                matched_rows = []
                for p in self.proposals:
                    if (
                        p["status"] == "pending"
                        and p["action"] == "update"
                        and p["matched_anime_title"] == params["title"]
                        and p["field_name"] == params["field_name"]
                    ):
                        new_status = (
                            "approved"
                            if (p.get("proposed_value") or "").strip() == params["applied_val"]
                            else "superseded"
                        )
                        p["status"] = new_status
                        matched_rows.append((new_status,))
                self._last_rows = matched_rows
                self.rowcount = len(matched_rows)
            elif "ACTION = 'INSERT'" in sql_up:
                titles = set(params["titles"])
                changed = 0
                for p in self.proposals:
                    if p["status"] == "pending" and p["action"] == "insert" and p["target_title"] in titles:
                        p["status"] = "approved"
                        changed += 1
                self.rowcount = changed

    def fetchall(self) -> list[tuple]:
        return list(self._last_rows)

    def fetchone(self) -> tuple | None:
        return self._last_rows[0] if self._last_rows else None

    def executemany(self, sql: str, params_seq: list[object], *, returning: bool = False) -> None:
        self._many_counts: list[int] = []
        for params in params_seq:
            self.execute(sql, params)
            self._many_counts.append(self.rowcount)
        self._many_idx = 0
        if self._many_counts:
            self.rowcount = self._many_counts[0]

    def nextset(self) -> bool:
        self._many_idx += 1
        if self._many_idx < len(self._many_counts):
            self.rowcount = self._many_counts[self._many_idx]
            return True
        return False


class ProposalSyncFakeConn:
    def __init__(self, rows_by_title: dict[str, dict], proposals: list[dict]) -> None:
        self.cur = ProposalSyncFakeCursor(rows_by_title, proposals)
        self.committed = False

    def __enter__(self) -> "ProposalSyncFakeConn":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def cursor(self) -> ProposalSyncFakeCursor:
        return self.cur

    def commit(self) -> None:
        self.committed = True


class CollectWeeklyProposalsTests(unittest.TestCase):
    def test_four_source_merge_refinement_and_red_conflicts(self) -> None:
        live = {
            "あかね噺 2期": {
                "title": "あかね噺 2期",
                "atype": "TVA",
                "time_begin": "2027-01-31",
                "episode": None,
                "official_site": "https://akane-banashi.com/",
                "official_twi": None,
                "cour_type": None,
                "release_mode": None,
                "broadcast_slot": None,
                "stream_platform": None,
                "bgm_id": 500,
                "syoboi_tid": 8110,
            },
            "作品B": {
                "title": "作品B",
                "atype": "TVA",
                "time_begin": "2027-04-31",
                "episode": None,
                "official_site": None,
                "official_twi": "https://x.com/existing_b",
                "cour_type": None,
                "release_mode": None,
                "broadcast_slot": None,
                "stream_platform": None,
                "bgm_id": None,
                "syoboi_tid": None,
            },
        }
        dedup_idx = build_db_dedup_index([("あかね噺 2期", None, 500, 8110, "2027-01-31"), ("作品B", None, None, None, "2027-04-31")])

        raw_proposals = [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "source_kind": "entry",
                "source_tier": 1,
                "action": "update",
                "target_title": "あかね噺 2期",
                "matched_anime_title": "あかね噺 2期",
                "field_name": "time_begin",
                "proposed_value": "2027-01-09 23:30:00",
                "payload_json": {},
                "confidence": "high",
                "evidence_url": "https://www.at-x.com/program/detail/?id=21068",
                "evidence_quote": "2027年1月9日 23:30スタート",
                "extractor_kind": "rule_atx",
            },
            {
                "id": "22222222-2222-2222-2222-222222222222",
                "source_kind": "youtube_video",
                "source_tier": 1,
                "action": "update",
                "target_title": "あかね噺 2期",
                "matched_anime_title": "あかね噺 2期",
                "field_name": "official_twi",
                "proposed_value": "@akanebanashi_PR",
                "payload_json": {},
                "confidence": "high",
                "evidence_url": "https://www.youtube.com/watch?v=abc",
                "evidence_quote": "公式X: @akanebanashi_PR",
                "extractor_kind": "llm_youtube",
            },
            {
                "id": "33333333-3333-3333-3333-333333333333",
                "source_kind": "entry",
                "source_tier": 2,
                "action": "update",
                "target_title": "作品B",
                "matched_anime_title": "作品B",
                "field_name": "episode",
                "proposed_value": "12",
                "payload_json": {},
                "confidence": "high",
                "evidence_url": "https://natalie.mu/comic/news/1",
                "evidence_quote": "全12話",
                "extractor_kind": "llm_news",
            },
            {
                "id": "44444444-4444-4444-4444-444444444444",
                "source_kind": "entry",
                "source_tier": 2,
                "action": "insert",
                "target_title": "完全新作アニメ",
                "matched_anime_title": None,
                "field_name": None,
                "proposed_value": None,
                "payload_json": {"atype": "TVA", "time_begin": "2027-07-31", "official_site": "https://brandnew.jp/"},
                "confidence": "high",
                "evidence_url": "https://moca-news.net/artdisp.php?artid=1",
                "evidence_quote": "2027年7月放送決定",
                "extractor_kind": "llm_news",
            },
        ]

        p_upd, p_ins, p_rev = cwp.proposals_from_anime_proposals(raw_proposals, live, dedup_idx)

        # Bangumi gives date-only 2027-01-09 for あかね噺 2期 (compatible refinement with 23:30:00!),
        # and gives conflicting episode=24 for 作品B!
        bgm_upd = cwp.proposals_from_bgm(
            [
                {
                    "db_title": "あかね噺 2期",
                    "match": "exact",
                    "bgm_id": 500,
                    "bgm_name": "あかね噺 2期",
                    "new_time_begin_date": "2027-01-09",
                },
                {
                    "db_title": "作品B",
                    "match": "exact",
                    "bgm_id": 600,
                    "new_bgm_id": 600,
                    "bgm_name": "作品B",
                    "new_episode": 24,
                },
            ]
        )

        # External gives official_twi mismatch vs DB for 作品B -> RED_CONFLICT
        ext_upd, ext_rev = cwp.proposals_from_external(
            [
                {
                    "db_title": "作品B",
                    "field": "official_x",
                    "value": "https://x.com/different_b",
                    "confidence": "high",
                    "evidence_url": "https://b.jp/",
                    "source": "external-check",
                }
            ]
        )

        res = cwp.merge_weekly_proposals(
            live_by_title=live,
            update_candidates=[*p_upd, *bgm_upd, *ext_upd],
            insert_candidates=p_ins,
            extra_review=[*p_rev, *ext_rev],
        )

        by_title = {r["db_title"]: r for r in res["update_plan_rows"]}
        self.assertIn("あかね噺 2期", by_title)
        self.assertEqual(by_title["あかね噺 2期"]["new_time_begin"], "")
        self.assertEqual(by_title["あかね噺 2期"]["new_official_twi"], "https://x.com/akanebanashi_PR")
        self.assertIn("official_twi:22222222-2222-2222-2222-222222222222", by_title["あかね噺 2期"]["proposal_ids"])
        atx_reviews = [r for r in res["review_rows"] if r["db_title"] == "あかね噺 2期" and r["field"] == "time_begin"]
        self.assertEqual(len(atx_reviews), 1)
        self.assertEqual(atx_reviews[0]["severity"], "REVIEW")
        self.assertIn("atx_not_guaranteed_fastest", atx_reviews[0]["reason"])
        self.assertEqual(atx_reviews[0]["source_tier"], "3")

        # 作品B has new_bgm_id=600 in ready plan, while episode (12 vs 24) and official_twi (DB vs external) are RED_CONFLICT
        self.assertEqual(by_title["作品B"]["new_bgm_id"], "600")
        red = [r for r in res["review_rows"] if r["severity"] == "RED_CONFLICT"]
        self.assertEqual(len(red), 2)
        self.assertEqual({(r["db_title"], r["field"]) for r in red}, {("作品B", "episode"), ("作品B", "official_twi")})

        # Insert candidate merged cleanly
        self.assertEqual(len(res["insert_plan_rows"]), 1)
        self.assertEqual(res["insert_plan_rows"][0]["title"], "完全新作アニメ")
        self.assertEqual(res["insert_plan_rows"][0]["proposal_ids"], "44444444-4444-4444-4444-444444444444")

        md = cwp.render_weekly_report(
            result=res,
            counts_by_source={"anime_proposals": 4, "bangumi": 2, "syoboi": 0, "external": 1},
            seasons=["2027-01"],
            update_plan_path=Path("work/weekly_update_plan.tsv"),
            insert_plan_path=Path("work/weekly_insert_plan.tsv"),
            review_out_path=Path("work/weekly_review.tsv"),
            proposals_table_exists=True,
        )
        self.assertIn("🔴 CONFLICT", md)
        self.assertIn("作品B", md)

    def test_rule_atx_priority_and_earliest_time_resolution(self) -> None:
        live = {
            t: {
                "title": t,
                "atype": "TVA",
                "time_begin": "2027-01-31",
                "episode": None,
                "official_site": None,
                "official_twi": None,
                "cour_type": None,
                "release_mode": None,
                "broadcast_slot": None,
                "stream_platform": None,
                "bgm_id": None,
                "syoboi_tid": None,
            }
            for t in ("SoloATX", "LaterATX", "EarlierATX")
        }
        dedup_idx = build_db_dedup_index([(t, None, None, None, "2027-01-31") for t in live])

        raw_proposals = [
            {
                "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "source_kind": "entry",
                "source_tier": 1,
                "action": "update",
                "target_title": "SoloATX",
                "matched_anime_title": "SoloATX",
                "field_name": "time_begin",
                "proposed_value": "2027-01-12 21:00:00",
                "payload_json": {},
                "confidence": "high",
                "evidence_url": "https://www.at-x.com/program/detail/1",
                "evidence_quote": "2027年1月12日 21:00スタート",
                "extractor_kind": "rule_atx",
            },
            {
                "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "source_kind": "entry",
                "source_tier": 3,
                "action": "update",
                "target_title": "LaterATX",
                "matched_anime_title": "LaterATX",
                "field_name": "time_begin",
                "proposed_value": "2027-01-12 21:00:00",
                "payload_json": {},
                "confidence": "medium",
                "evidence_url": "https://www.at-x.com/program/detail/2",
                "evidence_quote": "2027年1月12日 21:00スタート",
                "extractor_kind": "rule_atx",
            },
            {
                "id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "source_kind": "entry",
                "source_tier": 3,
                "action": "update",
                "target_title": "EarlierATX",
                "matched_anime_title": "EarlierATX",
                "field_name": "time_begin",
                "proposed_value": "2027-01-08 21:00:00",
                "payload_json": {},
                "confidence": "medium",
                "evidence_url": "https://www.at-x.com/program/detail/3",
                "evidence_quote": "2027年1月8日 21:00スタート",
                "extractor_kind": "rule_atx",
            },
        ]
        p_upd, _, p_rev = cwp.proposals_from_anime_proposals(raw_proposals, live, dedup_idx)

        ext_upd, ext_rev = cwp.proposals_from_external(
            [
                {
                    "db_title": "LaterATX",
                    "field": "time_begin",
                    "value": "2027-01-09 24:00:00",
                    "confidence": "high",
                    "evidence_url": "https://cal.syoboi.jp/tid/1",
                    "source": "syoboi",
                },
                {
                    "db_title": "EarlierATX",
                    "field": "time_begin",
                    "value": "2027-01-09 24:00:00",
                    "confidence": "high",
                    "evidence_url": "https://cal.syoboi.jp/tid/2",
                    "source": "syoboi",
                },
            ]
        )

        # Even with min_confidence='medium', solo AT-X must stay in REVIEW.
        res = cwp.merge_weekly_proposals(
            live_by_title=live,
            update_candidates=[*p_upd, *ext_upd],
            insert_candidates=[],
            extra_review=[*p_rev, *ext_rev],
            min_confidence="medium",
        )

        by_title = {r["db_title"]: r for r in res["update_plan_rows"]}
        self.assertNotIn("SoloATX", by_title)
        self.assertIn("LaterATX", by_title)
        self.assertEqual(by_title["LaterATX"]["new_time_begin"], "2027-01-09 24:00:00")
        self.assertIn("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", by_title["LaterATX"]["superseded_proposal_ids"])
        self.assertNotIn("EarlierATX", by_title)

        reviews = {r["db_title"]: r for r in res["review_rows"]}
        self.assertEqual(reviews["SoloATX"]["severity"], "REVIEW")
        self.assertIn("atx_not_guaranteed_fastest", reviews["SoloATX"]["reason"])
        self.assertEqual(reviews["EarlierATX"]["severity"], "RED_CONFLICT")
        self.assertIn("multi_source_time_conflict", reviews["EarlierATX"]["reason"])

    def test_apply_plan_writeback_marks_approved_superseded_and_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            update_plan = tmp_dir / "weekly_update_plan.tsv"
            update_plan.write_text(
                "db_title\told_time_begin\tnew_episode\tproposal_ids\tsuperseded_proposal_ids\n"
                "作品A\t2027-01-01\t12\tepisode:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa\tbbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb\n",
                encoding="utf-8-sig",
            )
            insert_plan = tmp_dir / "weekly_insert_plan.tsv"
            insert_plan.write_text(
                "title\tatype\ttime_begin\tproposal_ids\n"
                "新作X\tTVA\t2027-04-01\tdddddddd-dddd-dddd-dddd-dddddddddddd\n",
                encoding="utf-8-sig",
            )
            decisions_tsv = tmp_dir / "decisions.tsv"
            decisions_tsv.write_text(
                "proposal_id\tstatus\treview_note\n"
                "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee\trejected\tfalse positive\n",
                encoding="utf-8-sig",
            )

            live_rows = {
                "作品A": {"time_begin": "2027-01-01", "episode": None},
            }
            proposals = [
                {
                    "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "status": "pending",
                    "action": "update",
                    "target_title": "作品A",
                    "matched_anime_title": "作品A",
                    "field_name": "episode",
                    "proposed_value": "12",
                },
                {
                    "id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                    "status": "pending",
                    "action": "update",
                    "target_title": "作品A",
                    "matched_anime_title": "作品A",
                    "field_name": "time_begin",
                    "proposed_value": "2027-01-31",
                },
                {
                    "id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                    "status": "pending",
                    "action": "update",
                    "target_title": "作品A",
                    "matched_anime_title": "作品A",
                    "field_name": "episode",
                    "proposed_value": "13",
                },
                {
                    "id": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                    "status": "pending",
                    "action": "insert",
                    "target_title": "新作X",
                    "matched_anime_title": None,
                    "field_name": None,
                    "proposed_value": None,
                },
                {
                    "id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                    "status": "pending",
                    "action": "update",
                    "target_title": "作品A",
                    "matched_anime_title": "作品A",
                    "field_name": "official_twi",
                    "proposed_value": "https://x.com/wrong",
                },
            ]

            conn = ProposalSyncFakeConn(live_rows, proposals)
            with mock.patch.object(ap, "connect_db", return_value=conn):
                upd_res = ap.apply_plan(update_plan, Path("env.txt"), run=True, reconcile_proposals=True)
                ins_res = ap.apply_insert_plan(
                    insert_plan, Path("env.txt"), run=True, confirm_insert=True, reconcile_proposals=True
                )
                dec_res = ap.apply_proposal_decisions(decisions_tsv, Path("env.txt"), run=True)

            self.assertEqual(upd_res["counts"]["episode"], 1)
            self.assertEqual(ins_res["inserted"], 1)
            self.assertEqual(dec_res["rejected"], 1)
            by_id = {p["id"]: p["status"] for p in proposals}
            self.assertEqual(by_id["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"], "approved")
            self.assertEqual(by_id["bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"], "superseded")
            self.assertEqual(by_id["cccccccc-cccc-cccc-cccc-cccccccccccc"], "superseded")
            self.assertEqual(by_id["dddddddd-dddd-dddd-dddd-dddddddddddd"], "approved")
            self.assertEqual(by_id["eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"], "rejected")


class TestStage3PostgresIntegration(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("BGM_LIST_TEST_DSN"), "Set BGM_LIST_TEST_DSN to run real PostgreSQL Stage 3 tests.")
    def test_end_to_end_collect_and_apply_writeback_on_real_postgres(self) -> None:
        import psycopg

        dsn = os.environ["BGM_LIST_TEST_DSN"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.anime_list (
                        time_begin text,
                        week integer,
                        atype text,
                        title_chi text,
                        title text PRIMARY KEY,
                        title_eng text,
                        source text,
                        episode integer,
                        duration integer,
                        studio text,
                        comm text,
                        official_site text,
                        official_twi text,
                        thread_s1 text,
                        resolution text,
                        web date,
                        updatetime timestamptz,
                        disc_release date,
                        cour_type text,
                        release_mode text,
                        broadcast_slot text,
                        stream_platform text,
                        bgm_id integer,
                        syoboi_tid integer,
                        broadcast_note text,
                        web_note text
                    )
                    """
                )
                conn.execute("DELETE FROM feed_manager.anime_proposals WHERE target_title LIKE '__PyStage3_%'")
                conn.execute("DELETE FROM public.anime_list WHERE title LIKE '__PyStage3_%'")
                conn.execute(
                    """
                    INSERT INTO public.anime_list (title, atype, time_begin, bgm_id)
                    VALUES ('__PyStage3_AnimeA', 'TVA', '2027-01-15', 990001)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO feed_manager.anime_proposals (
                        id, source_kind, source_tier, dedup_key, action,
                        target_title, matched_anime_title, bgm_id, field_name,
                        old_value, proposed_value, payload_json, confidence,
                        evidence_url, evidence_quote, extractor_kind, status
                    ) VALUES
                    (
                        '11111111-1111-1111-1111-111111111111'::uuid,
                        'entry', 1, 'py:s3:1', 'update',
                        '__PyStage3_AnimeA', '__PyStage3_AnimeA', 990001, 'time_begin',
                        '2027-01-15', '2027-01-15 24:30:00', '{}'::jsonb, 'high',
                        'https://www.at-x.com/1', '2027年1月15日 24:30スタート', 'rule_atx', 'pending'
                    ),
                    (
                        '55555555-5555-5555-5555-555555555555'::uuid,
                        'entry', 2, 'py:s3:5', 'update',
                        '__PyStage3_AnimeA', '__PyStage3_AnimeA', 990001, 'time_begin',
                        '2027-01-15', '2027-01-31', '{}'::jsonb, 'medium',
                        'https://natalie.mu/5', '2027年1月放送', 'llm_news', 'pending'
                    ),
                    (
                        '22222222-2222-2222-2222-222222222222'::uuid,
                        'entry', 1, 'py:s3:2', 'update',
                        '__PyStage3_AnimeA', '__PyStage3_AnimeA', 990001, 'official_site',
                        NULL, 'https://conflict-a.example.jp/', '{}'::jsonb, 'high',
                        'https://youtube.com/2', 'サイトA', 'llm_youtube', 'pending'
                    ),
                    (
                        '44444444-4444-4444-4444-444444444444'::uuid,
                        'entry', 2, 'py:s3:4', 'update',
                        '__PyStage3_AnimeA', '__PyStage3_AnimeA', 990001, 'official_site',
                        NULL, 'https://conflict-b.example.jp/', '{}'::jsonb, 'medium',
                        'https://moca.news/4', 'サイトB', 'llm_news', 'pending'
                    ),
                    (
                        '33333333-3333-3333-3333-333333333333'::uuid,
                        'entry', 2, 'py:s3:3', 'insert',
                        '__PyStage3_NewB', NULL, NULL, NULL,
                        NULL, NULL, '{"atype":"TVA","time_begin":"2027-04-01"}'::jsonb, 'medium',
                        'https://anime.eiga.com/3', '新作発表', 'llm_news', 'pending'
                    ),
                    (
                        '66666666-6666-6666-6666-666666666666'::uuid,
                        'entry', 2, 'py:s3:6', 'update',
                        '__PyStage3_AnimeA', '__PyStage3_AnimeA', 990001, 'broadcast_slot',
                        NULL, 'ノイタミナ', '{}'::jsonb, 'medium',
                        'https://moca.news/6', '误报', 'llm_news', 'pending'
                    )
                    """
                )
                conn.commit()

            upd_plan = tmp_dir / "weekly_update_plan.tsv"
            ins_plan = tmp_dir / "weekly_insert_plan.tsv"
            rev_tsv = tmp_dir / "weekly_review.tsv"
            rep_md = tmp_dir / "weekly_review_report.md"
            decisions_tsv = tmp_dir / "decisions.tsv"
            decisions_tsv.write_text(
                "proposal_id\tstatus\treview_note\n"
                "66666666-6666-6666-6666-666666666666\trejected\tpg_test_reject\n",
                encoding="utf-8-sig",
            )
            empty_ext = tmp_dir / "empty_ext.json"
            empty_ext.write_text("[]", encoding="utf-8")

            with mock.patch.object(cwp, "connect_db", side_effect=lambda _env, **_kw: psycopg.connect(dsn)):
                with mock.patch.object(
                    sys,
                    "argv",
                    [
                        "collect_weekly_proposals.py",
                        "--seasons",
                        "2027-01",
                        "2027-04",
                        "--skip-bangumi",
                        "--skip-syoboi",
                        "--external",
                        str(empty_ext),
                        "--update-plan-out",
                        str(upd_plan),
                        "--insert-plan-out",
                        str(ins_plan),
                        "--review-out",
                        str(rev_tsv),
                        "--report-out",
                        str(rep_md),
                    ],
                ):
                    cwp.main()

            self.assertTrue(upd_plan.exists())
            self.assertTrue(ins_plan.exists())
            self.assertIn("🔴 CONFLICT", rep_md.read_text(encoding="utf-8"))

            with mock.patch.object(ap, "connect_db", side_effect=lambda _env, **_kw: psycopg.connect(dsn)):
                ap.apply_plan(upd_plan, Path("env.txt"), run=True, reconcile_proposals=True)
                ap.apply_insert_plan(ins_plan, Path("env.txt"), run=True, confirm_insert=True, reconcile_proposals=True)
                ap.apply_proposal_decisions(decisions_tsv, Path("env.txt"), run=True)

            with psycopg.connect(dsn) as conn:
                tb = conn.execute(
                    "SELECT time_begin FROM public.anime_list WHERE title = '__PyStage3_AnimeA'"
                ).fetchone()
                self.assertEqual(tb, ("2027-01-15 24:30:00",))
                site = conn.execute(
                    "SELECT official_site FROM public.anime_list WHERE title = '__PyStage3_AnimeA'"
                ).fetchone()
                self.assertEqual(site, (None,))
                inserted = conn.execute(
                    "SELECT time_begin FROM public.anime_list WHERE title = '__PyStage3_NewB'"
                ).fetchone()
                self.assertEqual(inserted, ("2027-04-01",))
                statuses = dict(
                    conn.execute(
                        "SELECT id::text, status FROM feed_manager.anime_proposals WHERE target_title LIKE '__PyStage3_%'"
                    ).fetchall()
                )
                self.assertEqual(statuses["11111111-1111-1111-1111-111111111111"], "approved")
                self.assertEqual(statuses["55555555-5555-5555-5555-555555555555"], "superseded")
                self.assertEqual(statuses["22222222-2222-2222-2222-222222222222"], "pending")
                self.assertEqual(statuses["44444444-4444-4444-4444-444444444444"], "pending")
                self.assertEqual(statuses["33333333-3333-3333-3333-333333333333"], "approved")
                self.assertEqual(statuses["66666666-6666-6666-6666-666666666666"], "rejected")
                conn.execute("DELETE FROM feed_manager.anime_proposals WHERE target_title LIKE '__PyStage3_%'")
                conn.execute("DELETE FROM public.anime_list WHERE title LIKE '__PyStage3_%'")
                conn.commit()


if __name__ == "__main__":
    unittest.main()
