import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import apply_plan as ap  # noqa: E402
from bgm_match import jp_fuzzy_placeholder  # noqa: E402
from discover_new import (  # noqa: E402
    discover_missing_entries,
    is_likely_japanese_anime,
    season_to_date_bounds,
)
from test_apply_plan import FakeConn  # noqa: E402


class DiscoverNewTests(unittest.TestCase):
    def test_season_bounds_and_fuzzy_placeholders(self) -> None:
        self.assertEqual(season_to_date_bounds("2027-01"), ("2026-12-01", "2027-03-01"))
        self.assertEqual(season_to_date_bounds("2027-04"), ("2027-03-01", "2027-06-01"))
        self.assertEqual(jp_fuzzy_placeholder("2027年4月"), "2027-04-31")
        self.assertEqual(jp_fuzzy_placeholder("2027年春"), "2027-04-31")
        self.assertEqual(jp_fuzzy_placeholder("2027年", current_year=2099), "2027-12-31")
        self.assertEqual(jp_fuzzy_placeholder("2027年", current_year=2027), "")

    def test_japanese_filter_and_dedup_and_enrichment(self) -> None:
        self.assertTrue(is_likely_japanese_anime({"name": "テストアニメ", "name_cn": "测试动画", "infobox": ""}))
        self.assertFalse(
            is_likely_japanese_anime(
                {"name": "凡人修仙传", "name_cn": "凡人修仙传", "infobox": "|播放平台=哔哩哔哩"}
            )
        )

        db_rows = [
            ("既存アニメ", "已有动画", 1001, 8001, "2027-01-05 24:00:00"),
            ("シリーズ作品", "系列作", 1002, 8002, "2025-04-01"),
        ]
        subjects = [
            {
                "id": 1001,
                "name": "既存アニメ",
                "name_cn": "已有动画",
                "date": "2027-01-05",
                "platform": 1,
                "eps": 12,
                "infobox": "|官方网站=https://exist.jp",
                "aliases": [],
            },
            {
                "id": 2001,
                "name": "新作アニメ",
                "name_cn": "新作动画",
                "date": "2027-04-03",
                "platform": 1,
                "eps": 12,
                "infobox": "|官方网站=https://new-anime.jp|[官X|https://x.com/new_anime]",
                "aliases": [],
            },
        ]
        sy_index = {"8200": {"title": "新作アニメ", "last_update": "2027-01-01 00:00:00"}}
        sy_details = {
            8200: {
                "TID": "8200",
                "Title": "新作アニメ",
                "Cat": "1",
                "FirstYear": "2027",
                "FirstMonth": "4",
                "FirstCh": "TOKYO MX",
                "Comment": "ノイタミナ枠",
                "SubTitles": "",
            }
        }
        sy_progs = {
            8200: [
                {
                    "TID": "8200",
                    "Count": "1",
                    "StTime": "2027-04-04 00:55:00",
                    "Flag": "2",
                    "Deleted": "0",
                    "ChID": "19",
                    "ProgComment": "",
                }
            ]
        }
        props = discover_missing_entries(
            db_rows=db_rows,
            subjects=subjects,
            time1="2026-12-01",
            time2="2027-06-01",
            syoboi_details=sy_details,
            syoboi_progs=sy_progs,
            syoboi_channels={"19": "TOKYO MX"},
            syoboi_index=sy_index,
        )
        self.assertEqual(len(props), 1)
        p = props[0]
        self.assertEqual(p["title"], "新作アニメ")
        self.assertEqual(p["title_chi"], "新作动画")
        self.assertEqual(p["time_begin"], "2027-04-03 24:55:00")
        self.assertEqual(p["broadcast_slot"], "ノイタミナ")
        self.assertEqual(p["bgm_id"], "2001")
        self.assertEqual(p["syoboi_tid"], "8200")
        self.assertEqual(p["sources"], "bangumi+syoboi")

    def test_apply_insert_plan_guards_and_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ins = Path(tmp) / "insert.tsv"
            ins.write_text(
                "title\ttitle_chi\tatype\ttime_begin\tepisode\tbgm_id\tsyoboi_tid\n"
                "既存\t已有\tTVA\t2027-01-01\t12\t100\t800\n"
                "重ID\t重ID\tTVA\t2027-01-02\t12\t100\t\n"
                "全新番\t全新番中文\tTVA\t2027-04-03 24:55:00\t12\t200\t820\n",
                encoding="utf-8-sig",
            )
            fake_rows = {"既存": {"bgm_id": 100, "syoboi_tid": 800}}
            conn = FakeConn(fake_rows)
            with mock.patch.object(ap, "connect_db", return_value=conn):
                with self.assertRaises(SystemExit):
                    ap.apply_insert_plan(ins, Path("env.txt"), run=True, confirm_insert=False)
                dry = ap.apply_insert_plan(ins, Path("env.txt"), run=False)
                self.assertEqual(dry["inserted"], 1)
                self.assertEqual(len(dry["skipped"]), 2)
                live = ap.apply_insert_plan(ins, Path("env.txt"), run=True, confirm_insert=True)
                self.assertEqual(live["inserted"], 1)
                self.assertIn("全新番", fake_rows)
                self.assertEqual(fake_rows["全新番"]["bgm_id"], 200)


if __name__ == "__main__":
    unittest.main()
