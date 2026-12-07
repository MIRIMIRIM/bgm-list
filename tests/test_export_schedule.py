import datetime as dt
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.export_schedule import (  # noqa: E402
    build_category_tag_label,
    build_meta_tags,
    build_watchlist_items,
    classify_bucket,
    compute_actual_sort_key,
    compute_schedule_view,
    format_search_index_json,
    month_to_season_code,
    normalize_category,
    normalize_url,
    parse_flexible_date,
    parse_time_begin,
)


class ExportScheduleTests(unittest.TestCase):
    def test_season_anchor_day31_without_time_is_date_tbd(self) -> None:
        self.assertEqual(parse_time_begin("2027-01-31"), (None, None))
        self.assertEqual(parse_time_begin("2026-04-31"), (None, None))
        self.assertEqual(parse_time_begin("2026-07-31"), (None, None))
        self.assertEqual(parse_time_begin("2026-10-31"), (None, None))
        self.assertEqual(parse_time_begin("2026-12-31"), (None, None))

    def test_day31_with_time_is_preserved(self) -> None:
        self.assertEqual(parse_time_begin("2025-12-31 22:00:00"), ("2025-12-31", "22:00"))
        self.assertEqual(parse_time_begin("2021-07-31 24:00:00"), ("2021-07-31", "24:00"))

    def test_time_only_preserved_for_placeholder_dates(self) -> None:
        self.assertEqual(parse_time_begin("2024-02-31 08:30:00"), (None, "08:30"))
        self.assertEqual(parse_time_begin("2026-04-31 25:30:00"), (None, "25:30"))
        self.assertEqual(parse_time_begin("2099-12-31 23:00:00"), (None, "23:00"))

    def test_double_space_between_date_and_time(self) -> None:
        self.assertEqual(parse_time_begin("2026-04-12  07:00:00"), ("2026-04-12", "07:00"))
        self.assertEqual(parse_time_begin("2022-03-10 17:00;00"), ("2022-03-10", "17:00"))
        self.assertEqual(parse_time_begin("2021-04-04 0.979166667"), ("2021-04-04", "23:30"))
        self.assertEqual(parse_time_begin("2018-04-08 0.875:00"), ("2018-04-08", "21:00"))
        self.assertEqual(parse_time_begin("2021夏"), (None, None))

    def test_bucket_classification_and_x_handle_cleanup(self) -> None:
        self.assertEqual(month_to_season_code(2017, 12), "2018-01")
        self.assertEqual(month_to_season_code(2026, 3), "2026-04")
        self.assertEqual(classify_bucket("2099-12-31", "TVA"), ("tba", "tba"))
        self.assertEqual(classify_bucket("2099-12-31", "MOV"), ("tba", "tba"))
        self.assertEqual(classify_bucket("2027-12-31", "TVA"), ("tba", "2027"))
        self.assertEqual(classify_bucket("2025-12-31 22:00:00", "TVA"), ("season", "2026-01"))
        self.assertEqual(classify_bucket("2026-12-11", "MOV"), ("movie", "2026"))
        self.assertEqual(classify_bucket("2027-12-31", "MOV"), ("movie", "2027"))
        self.assertEqual(classify_bucket("2021夏", "OVA"), ("movie", "2021"))
        self.assertEqual(classify_bucket("2025-03-19", "OVA"), ("movie", "2025"))
        self.assertEqual(classify_bucket("2027-12-31", "OVA"), ("movie", "2027"))
        self.assertEqual(classify_bucket("2099-12-31", "OVA"), ("tba", "tba"))
        self.assertEqual(normalize_url("＠Helck_anime", is_x=True, strict=False), "https://x.com/Helck_anime")
        self.assertIsNone(normalize_url("2020/7/29", strict=False))

    def test_schedule_view_30h_to_24h_and_utc_ms(self) -> None:
        v = compute_schedule_view("2026-10-02", "25:53")
        self.assertEqual(v["orig_display"], "2026/10/02 25:53（周五）")
        self.assertEqual(v["actual_display_jst"], "2026/10/03 01:53（周六）")
        self.assertEqual(v["day_shift_jst"], 1)
        self.assertEqual(v["actual_weekday_jst"], "6")
        expected_utc_ms = int(
            dt.datetime(2026, 10, 2, 16, 53, tzinfo=dt.timezone.utc).timestamp() * 1000
        )
        self.assertEqual(v["actual_utc_ms"], expected_utc_ms)

    def test_schedule_view_cross_year_and_time_only(self) -> None:
        cross_year = compute_schedule_view("2026-12-31", "25:30")
        self.assertTrue(cross_year["is_cross_year"])
        self.assertEqual(cross_year["orig_display"], "2026/12/31 25:30（周四）")
        self.assertEqual(cross_year["actual_display_jst"], "2027/01/01 01:30（周五）")

        date_only = compute_schedule_view("2027-01-08", None)
        self.assertEqual(date_only["orig_display"], "2027/01/08（周五）时间待定")

        time_only = compute_schedule_view(None, "25:30")
        self.assertFalse(time_only["has_date"])
        self.assertTrue(time_only["has_time"])
        self.assertEqual(time_only["orig_display"], "日期待定 25:30")
        self.assertEqual(time_only["actual_display_jst"], "日期待定 01:30")
        self.assertEqual(time_only["time_only_minutes_jst"], 25 * 60 + 30)
        self.assertIsNone(time_only["actual_utc_ms"])

    def test_build_meta_tags(self) -> None:
        tags = build_meta_tags(
            episode=24,
            cour_type="2cour",
            release_mode="binge",
            broadcast_slot="ノイタミナ",
            stream_platform="Netflix",
        )
        self.assertEqual(
            tags,
            [
                {"label": "连续半年", "tone": "cour"},
                {"label": "全集上线", "tone": "binge"},
                {"label": "24集", "tone": "ep"},
                {"label": "ノイタミナ", "tone": "slot"},
                {"label": "Netflix", "tone": "platform"},
            ],
        )
        split_tags = build_meta_tags(
            episode=12,
            cour_type="split_2cour_1",
            release_mode="monthly",
            broadcast_slot=None,
            stream_platform=None,
        )
        self.assertEqual(
            split_tags,
            [
                {"label": "分割半年·上", "tone": "split"},
                {"label": "月更", "tone": "binge"},
                {"label": "12集", "tone": "ep"},
            ],
        )
        web_tags = build_meta_tags(
            episode=12,
            cour_type="long",
            release_mode="binge",
            broadcast_slot=None,
            stream_platform="Netflix",
            category="WEB",
        )
        self.assertEqual(
            web_tags,
            [
                {"label": "长期播出", "tone": "cour"},
                {"label": "全集上线", "tone": "binge"},
                {"label": "12集", "tone": "ep"},
            ],
        )
        self.assertEqual(build_category_tag_label("WEB", "Netflix"), "WEB · Netflix")
        self.assertEqual(build_category_tag_label("WEB", None), "WEB")
        self.assertEqual(build_category_tag_label("TVA", "Netflix"), "TV")

    def test_category_normalization(self) -> None:
        self.assertEqual(normalize_category("TVA"), "TVA")
        self.assertEqual(normalize_category("MOV"), "MOV")
        self.assertEqual(normalize_category("WEB"), "WEB")
        self.assertEqual(normalize_category("OAD"), "OVA")
        self.assertEqual(normalize_category("TVSP"), "SP")
        self.assertEqual(normalize_category(None), "OTHER")

    def test_movie_date_tbd_and_streaming_date_and_bare_url(self) -> None:
        self.assertEqual(parse_time_begin("2027-12-31", is_movie=True), (None, None))
        self.assertEqual(parse_time_begin("2026-02-31", is_movie=True), (None, None))
        self.assertEqual(parse_time_begin("2026-12-11", is_movie=True), ("2026-12-11", None))
        self.assertEqual(parse_flexible_date("2019/3/29"), "2019-03-29")
        self.assertEqual(parse_flexible_date("2022-04-28"), "2022-04-28")
        self.assertEqual(parse_flexible_date(dt.date(2026, 12, 23)), "2026-12-23")
        self.assertIsNone(parse_flexible_date(dt.date(2099, 12, 31)))
        self.assertIsNone(parse_flexible_date(""))
        self.assertEqual(normalize_url("verbara-movie.jp"), "https://verbara-movie.jp")
        with self.assertRaises(ValueError):
            normalize_url("javascript:alert(1)")

    def test_sort_key_orders_time_only_before_fully_tbd(self) -> None:
        dated = {"title_ja": "A", "broadcast_date_jst": "2027-01-04", "broadcast_time_30h": None}
        time_only = {"title_ja": "B", "broadcast_date_jst": None, "broadcast_time_30h": "25:00"}
        fully_tbd = {"title_ja": "C", "broadcast_date_jst": None, "broadcast_time_30h": None}
        ordered = sorted([fully_tbd, time_only, dated], key=compute_actual_sort_key)
        self.assertEqual([e["title_ja"] for e in ordered], ["A", "B", "C"])

    def test_line_per_entry_search_index_and_watchlist(self) -> None:
        raw = format_search_index_json(
            "2026-12-07T10:00:00+09:00",
            [["2027 1月", "/2027-01/"]],
            [["id1", "テストA", "测试A", "TV", 0, "2027/01/01"], ["id2", "テストB", "", "WEB", 0, "待定"]],
        )
        parsed = json.loads(raw)
        self.assertEqual(len(parsed["i"]), 2)
        self.assertIn('\n["id1","テストA","测试A","TV",0,"2027/01/01"],\n', raw)

        wl_seasons, wl_items = build_watchlist_items(
            raw_records=[
                {
                    "id": "old1",
                    "kind": "season",
                    "bucket": "2025-01",
                    "tba_year": None,
                    "title_ja": "旧番",
                    "title_zh": None,
                    "category": "TVA",
                    "raw_time_begin": "2025-01-01",
                    "has_date": True,
                    "has_time": False,
                    "episode": None,
                    "bgm_id": None,
                    "syoboi_tid": None,
                    "official_site": None,
                    "official_x": None,
                },
                {
                    "id": "cur1",
                    "kind": "season",
                    "bucket": "2027-01",
                    "tba_year": None,
                    "title_ja": "新番A",
                    "title_zh": "新番A中",
                    "category": "TVA",
                    "raw_time_begin": "2027-01-09 23:30:00",
                    "has_date": True,
                    "has_time": True,
                    "episode": None,
                    "cour_type": "2cour",
                    "broadcast_slot": "IMAnimation",
                    "bgm_id": 100,
                    "syoboi_tid": 8110,
                    "official_site": "https://a.jp",
                    "official_x": "https://x.com/a",
                },
                {
                    "id": "tba2027",
                    "kind": "tba",
                    "bucket": "2027",
                    "tba_year": 2027,
                    "title_ja": "定档年番",
                    "title_zh": None,
                    "category": "TVA",
                    "raw_time_begin": "2027-12-31",
                    "has_date": False,
                    "has_time": False,
                    "episode": None,
                    "bgm_id": 200,
                    "syoboi_tid": None,
                    "official_site": "https://b.jp",
                    "official_x": None,
                },
                {
                    "id": "mov2025",
                    "kind": "movie",
                    "bucket": "2025",
                    "tba_year": None,
                    "title_ja": "劇場版テスト",
                    "title_zh": "剧场版测试",
                    "category": "MOV",
                    "raw_time_begin": "2025-11-01",
                    "has_date": True,
                    "has_time": False,
                    "episode": None,
                    "streaming_date": "2026-04-01",
                    "disc_release_date": None,
                    "bgm_id": 300,
                    "syoboi_tid": None,
                    "official_site": "https://m.jp",
                    "official_x": "https://x.com/m",
                },
            ],
            default_season="2027-01",
            default_movie_year="2027",
            current_year=2026,
        )
        self.assertEqual(wl_seasons, ["2027-01"])
        self.assertEqual([i["id"] for i in wl_items], ["cur1", "mov2025", "tba2027"])
        self.assertEqual(wl_items[0]["missing_fields"], ["episode"])
        self.assertEqual(wl_items[0]["cour_type"], "2cour")
        self.assertEqual(wl_items[0]["broadcast_slot"], "IMAnimation")
        self.assertNotIn("web", wl_items[0])
        self.assertNotIn("disc_release", wl_items[0])
        self.assertEqual(wl_items[1]["missing_fields"], ["disc_release"])
        self.assertEqual(wl_items[1]["web"], "2026-04-01")
        self.assertIsNone(wl_items[1]["disc_release"])
        self.assertNotIn("episode", wl_items[1])
        self.assertEqual(wl_items[2]["missing_fields"], ["time_begin_date", "title_zh", "official_x"])


if __name__ == "__main__":
    unittest.main()
