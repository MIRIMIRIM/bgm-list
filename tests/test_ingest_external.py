import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from ingest_external import (  # noqa: E402
    ingest_findings,
    normalize_and_validate_finding,
    parse_findings_text,
    time_specificity,
)


class IngestExternalTests(unittest.TestCase):
    def test_parse_findings_supports_json_markdown_and_jsonl(self) -> None:
        arr = parse_findings_text('[{"db_title":"A","field":"episode","value":"12"}]')
        self.assertEqual(len(arr), 1)

        md = 'Daily report:\n```json\n[{"db_title":"B","field":"episode","value":"24"}]\n```\nDone.'
        md_items = parse_findings_text(md)
        self.assertEqual(len(md_items), 1)
        self.assertEqual(md_items[0]["db_title"], "B")

        jsonl = '{"db_title":"C","field":"episode","value":"13"}\n{"db_title":"D","field":"episode","value":"10"}\n'
        self.assertEqual(len(parse_findings_text(jsonl)), 2)

    def test_validation_rules_and_time_specificity(self) -> None:
        ok, err = normalize_and_validate_finding(
            {
                "db_title": "テスト",
                "field": "official_x",
                "value": "@demo_anime",
                "confidence": "high",
                "evidence_url": "https://demo.jp/",
            }
        )
        self.assertEqual(err, "")
        assert ok is not None
        self.assertEqual(ok["field"], "official_twi")
        self.assertEqual(ok["value"], "https://x.com/demo_anime")

        # Invalid enum & out-of-range episode rejected
        _, err_ct = normalize_and_validate_finding(
            {"db_title": "X", "field": "cour_type", "value": "5cour", "confidence": "high"}
        )
        self.assertIn("invalid cour_type", err_ct)

        _, err_ep = normalize_and_validate_finding(
            {"db_title": "X", "field": "episode", "value": "abc", "confidence": "high"}
        )
        self.assertIn("invalid episode", err_ep)

        self.assertEqual(time_specificity("2099-12-31"), 0)
        self.assertEqual(time_specificity("2027-12-31"), 1)
        self.assertEqual(time_specificity("2027-04-31"), 2)
        self.assertEqual(time_specificity("2027-04-04"), 3)
        self.assertEqual(time_specificity("2027-04-04 24:30:00"), 4)

    def test_ingest_splits_ready_review_and_policy_guards(self) -> None:
        live = {
            "あかね噺 2期": {
                "title": "あかね噺 2期",
                "atype": "TVA",
                "time_begin": "2027-01-09 23:30:00",
                "episode": None,
                "cour_type": None,
                "release_mode": None,
                "stream_platform": None,
                "broadcast_note": None,
            },
            "エレキシード": {
                "title": "エレキシード",
                "atype": "TVA",
                "time_begin": "2027-04-31",
                "episode": 12,
                "cour_type": None,
                "release_mode": None,
                "stream_platform": None,
                "broadcast_note": None,
            },
        }
        findings = [
            # High-conf empty episode fill -> ready
            {
                "db_title": "あかね噺 2期",
                "field": "episode",
                "value": "12",
                "confidence": "high",
                "evidence_url": "https://akanebanashi-anime.com/bd/",
                "evidence_quote": "全3巻・各巻4話",
                "source": "dot-bd",
            },
            # Policy block: stream_platform on non-binge TVA -> review
            {
                "db_title": "あかね噺 2期",
                "field": "stream_platform",
                "value": "Netflix",
                "confidence": "high",
                "evidence_url": "https://akanebanashi-anime.com/onair/",
                "source": "cue-onair",
            },
            # Time upgrade from 2027-04-31 -> 2027-04-04 24:30:00 -> ready
            {
                "db_title": "エレキシード",
                "field": "time_begin",
                "value": "2027-04-04 24:30",
                "confidence": "high",
                "evidence_url": "https://eleceed.jp/onair/",
                "source": "cue-onair",
            },
            # Already satisfied episode=12 -> skipped silently
            {
                "db_title": "エレキシード",
                "field": "episode",
                "value": "12",
                "confidence": "high",
                "evidence_url": "https://eleceed.jp/bd/",
                "source": "dot-bd",
            },
            # Medium confidence below default high -> review
            {
                "db_title": "あかね噺 2期",
                "field": "cour_type",
                "value": "2cour",
                "confidence": "medium",
                "evidence_url": "https://natalie.mu/comic/news/1",
                "source": "cue-news",
            },
            # Existing full 30h time differs -> review (never silently overwrite)
            {
                "db_title": "あかね噺 2期",
                "field": "time_begin",
                "value": "2027-01-09 24:00:00",
                "confidence": "high",
                "evidence_url": "https://akanebanashi-anime.com/onair/",
                "source": "cue-onair",
            },
        ]
        res = ingest_findings(findings, live, min_confidence="high")
        self.assertEqual(res["already_satisfied"], 1)
        self.assertEqual(len(res["plan_rows"]), 2)
        by_t = {r["db_title"]: r for r in res["plan_rows"]}
        self.assertEqual(by_t["あかね噺 2期"]["new_episode"], "12")
        self.assertEqual(by_t["エレキシード"]["new_time_begin"], "2027-04-04 24:30:00")
        self.assertEqual(len(res["review_rows"]), 3)
        reasons = {r["reason"].split(" ")[0] for r in res["review_rows"]}
        self.assertIn("policy_skip:", reasons)
        self.assertIn("below_min_confidence", reasons)
        self.assertIn("time_conflict_or_not_more_specific", reasons)

    def test_movie_web_and_disc_release_validation_and_policy(self) -> None:
        live = {
            "劇場版テスト": {
                "title": "劇場版テスト",
                "atype": "MOV",
                "time_begin": "2026-12-11",
                "web": None,
                "web_note": None,
                "disc_release": None,
            },
            "TV作品": {
                "title": "TV作品",
                "atype": "TVA",
                "time_begin": "2027-01-10 24:00:00",
                "web": None,
                "web_note": None,
                "disc_release": None,
            },
        }
        findings = [
            {
                "db_title": "劇場版テスト",
                "field": "streaming_date",
                "value": "2027-04-01",
                "confidence": "high",
                "evidence_url": "https://movie.jp/stream/",
                "source": "movie-check",
            },
            {
                "db_title": "劇場版テスト",
                "field": "web_note",
                "value": "限时免费公开",
                "confidence": "high",
                "evidence_url": "https://movie.jp/stream/",
                "source": "movie-check",
            },
            {
                "db_title": "劇場版テスト",
                "field": "bd_release",
                "value": "2027-06-23",
                "confidence": "high",
                "evidence_url": "https://movie.jp/bd/",
                "source": "movie-check",
            },
            {
                "db_title": "TV作品",
                "field": "disc_release",
                "value": "2027-05-26",
                "confidence": "high",
                "evidence_url": "https://tv.jp/bd/",
                "source": "movie-check",
            },
        ]
        res = ingest_findings(findings, live, min_confidence="high")
        self.assertEqual(len(res["plan_rows"]), 1)
        self.assertEqual(res["plan_rows"][0]["new_web"], "2027-04-01")
        self.assertEqual(res["plan_rows"][0]["new_web_note"], "限时免费公开")
        self.assertEqual(res["plan_rows"][0]["new_disc_release"], "2027-06-23")
        self.assertEqual(len(res["review_rows"]), 1)
        self.assertIn("only tracked for MOV/OVA", res["review_rows"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
