import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from syoboi_sync import (  # noqa: E402
    build_title_lookup_map,
    compute_span_months,
    count_episodes_from_subtitles,
    infer_broadcast_hints,
    match_db_title,
    parse_title_items,
    pick_fastest_premiere,
    to_30h_jst,
)


class SyoboiSyncTests(unittest.TestCase):
    def test_parse_title_items_and_episode_count(self) -> None:
        xml_text = """<?xml version="1.0" encoding="UTF-8"?>
        <TitleLookupResponse>
          <Result><Code>200</Code><Message/></Result>
          <TitleItems>
            <TitleItem id="7100">
              <TID>7100</TID>
              <Title>テストアニメ</Title>
              <FirstYear>2026</FirstYear>
              <FirstMonth>4</FirstMonth>
              <FirstEndYear>2026</FirstEndYear>
              <FirstEndMonth>9</FirstEndMonth>
              <FirstCh>フジテレビ</FirstCh>
              <SubTitles>*00*特番\n*01*はじまり\n*02*つづき\n*03*おわり</SubTitles>
              <Comment>ノイタミナ枠 連続2クール放送</Comment>
            </TitleItem>
          </TitleItems>
        </TitleLookupResponse>
        """
        items = parse_title_items(ET.fromstring(xml_text))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(count_episodes_from_subtitles(item["SubTitles"]), 3)
        # Sequel cumulative numbering (*171*..*173* = 3 episodes, not 173)
        self.assertEqual(count_episodes_from_subtitles("*171*a\n*172*b\n*173*c"), 3)
        span = compute_span_months(
            item["FirstYear"], item["FirstMonth"], item["FirstEndYear"], item["FirstEndMonth"]
        )
        self.assertEqual(span, 6)
        hints = infer_broadcast_hints(item["Comment"], item["FirstCh"], span)
        self.assertEqual(hints["cour_hint"], "2cour")
        self.assertEqual(hints["slot_hint"], "ノイタミナ")

    def test_infer_split_and_binge_and_platform(self) -> None:
        h1 = infer_broadcast_hints("分割2クールにて放送", "TBS", 3, title="テスト 第2クール")
        self.assertEqual(h1["cour_hint"], "split_2cour_2")

        h2 = infer_broadcast_hints("全12話一挙配信", "Netflix", 1)
        self.assertEqual(h2["release_hint"], "binge")
        self.assertEqual(h2["platform_hint"], "Netflix")

    def test_match_db_title_prefers_stored_tid_and_newest_remake(self) -> None:
        idx = {
            "100": {"title": "シャーマンキング", "last_update": "2010-01-01 00:00:00"},
            "5900": {"title": "シャーマンキング", "last_update": "2021-04-01 00:00:00"},
            "7200": {"title": "テスト 第2期", "last_update": "2026-01-01 00:00:00"},
        }
        exact_map, season_map = build_title_lookup_map(idx)
        self.assertEqual(match_db_title("シャーマンキング", None, idx, exact_map, season_map), (5900, "exact"))
        self.assertEqual(match_db_title("シャーマンキング", 100, idx, exact_map, season_map), (100, "stored-tid"))
        self.assertEqual(match_db_title("テスト 2期", None, idx, exact_map, season_map), (7200, "season-norm"))

    def test_prog_lookup_30h_conversion_and_fastest_premiere(self) -> None:
        self.assertEqual(to_30h_jst("2027-01-10 01:00:00"), "2027-01-09 25:00:00")
        self.assertEqual(to_30h_jst("2027-01-10 00:00:00"), "2027-01-09 24:00:00")
        self.assertEqual(to_30h_jst("2027-01-10 06:00:00"), "2027-01-10 06:00:00")
        self.assertEqual(to_30h_jst("2027-01-09 23:30:00"), "2027-01-09 23:30:00")

        progs = [
            {"TID": "8112", "Count": "1", "StTime": "2027-01-09 20:00:00", "Flag": "8", "Deleted": "0", "ChID": "19", "ProgComment": ""},  # rerun -> skip
            {"TID": "8112", "Count": "1", "StTime": "2027-01-09 19:00:00", "Flag": "2", "Deleted": "1", "ChID": "19", "ProgComment": ""},  # deleted -> skip
            {"TID": "8112", "Count": "1", "StTime": "2027-01-09 18:00:00", "Flag": "2", "Deleted": "0", "ChID": "19", "ProgComment": "先行上映会"},  # screening -> skip
            {"TID": "8112", "Count": "1", "StTime": "2027-01-10 01:00:00", "Flag": "2", "Deleted": "0", "ChID": "19", "ProgComment": ""},
            {"TID": "8112", "Count": "1", "StTime": "2027-01-10 02:30:00", "Flag": "2", "Deleted": "0", "ChID": "128", "ProgComment": ""},
        ]
        t30, ch, _ = pick_fastest_premiere(progs, {"19": "TOKYO MX", "128": "BS11"})
        self.assertEqual(t30, "2027-01-09 25:00:00")
        self.assertEqual(ch, "TOKYO MX")


if __name__ == "__main__":
    unittest.main()
