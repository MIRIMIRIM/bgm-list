import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from bgm_match import (  # noqa: E402
    classify_db_time_begin,
    extract_infobox_aliases,
    generate_proposals,
    jp_date_to_iso,
    parse_infobox,
)


class BgmMatchTests(unittest.TestCase):
    def test_classify_db_time_begin(self) -> None:
        self.assertEqual(classify_db_time_begin("2027-01-31")[0], "placeholder-date")
        self.assertEqual(classify_db_time_begin("2027-01-04")[0], "date-only")
        self.assertEqual(classify_db_time_begin("2027-01-04 21:30:00")[0], "full")
        self.assertEqual(classify_db_time_begin("2026-04-12  07:00:00")[0], "full")
        self.assertEqual(classify_db_time_begin("2026-04-31")[0], "invalid-date")

    def test_parse_infobox_extracts_dates_site_x_and_aliases(self) -> None:
        box = (
            "{{Infobox animanga/TVAnime\n"
            "|中文名= 测试番\n"
            "|别名={\n[英文名|Test Anime S2]\n[简称|测番]\n}\n"
            "|放送开始= 2027年1月8日\n"
            "|放送星期= 星期五\n"
            "|官方网站= https://example.jp/anime/\n"
            "|链接={\n[X|https://x.com/test_anime]\n}\n"
            "}}"
        )
        info = parse_infobox(box)
        self.assertEqual(jp_date_to_iso(info["onair"]), "2027-01-08")
        self.assertEqual(info["weekday"], "星期五")
        self.assertEqual(info["site"], "https://example.jp/anime/")
        self.assertEqual(info["x"], "https://x.com/test_anime")
        self.assertEqual(extract_infobox_aliases(box), ["Test Anime S2", "测番"])

    def test_generate_proposals_exact_and_alias_and_placeholder(self) -> None:
        subjects = [
            {
                "id": 1001,
                "name": "テストアニメ 2期",
                "name_cn": "测试动画 第2期",
                "date": "2027-01-08",
                "platform": 1,
                "infobox": (
                    "|放送开始= 2027年1月8日\n"
                    "|放送星期= 星期五\n"
                    "|官方网站= https://test.jp\n"
                    "|链接={[X|https://x.com/test_pr]}\n"
                ),
                "aliases": ["Test Anime S2"],
            },
            {
                "id": 1002,
                "name": "Cyberpunk: Edgerunners 2",
                "name_cn": "赛博朋克：边缘行者 2",
                "date": "2027-01-12",
                "platform": 5,
                "infobox": "|别名={[日文名|サイバーパンク2]}\n|官方网站= https://cp.jp",
                "aliases": ["サイバーパンク2"],
            },
        ]
        db_rows = [
            ("テストアニメ 2期", None, None, "2027-01-31", None, "TVA", None, None),
            ("サイバーパンク2", None, "Cyberpunk: Edgerunners 2", "2027-01-12", None, "WEB", None, None),
        ]
        proposals, no_match = generate_proposals(db_rows, subjects)
        self.assertEqual(len(no_match), 0)
        self.assertEqual(proposals[0]["match"], "exact")
        self.assertEqual(proposals[0]["new_title_chi"], "测试动画 第2期")
        self.assertEqual(proposals[0]["new_time_begin_date"], "2027-01-08")
        self.assertEqual(proposals[0]["new_official_site"], "https://test.jp")
        self.assertEqual(proposals[0]["new_official_twi"], "https://x.com/test_pr")
        self.assertEqual(proposals[1]["bgm_id"], 1002)
        self.assertEqual(proposals[1]["new_title_chi"], "赛博朋克：边缘行者 2")

    def test_season_norm_and_prefix_and_platform_ranking(self) -> None:
        subjects = [
            {"id": 1, "name": "世界最高の暗殺者、異世界貴族に転生する", "name_cn": "暗杀者 S1", "date": "2021-10-06", "platform": 1, "infobox": "", "aliases": []},
            {"id": 2, "name": "世界最高の暗殺者、異世界貴族に転生する Season 2", "name_cn": "暗杀者 第二季", "date": "", "platform": 1, "infobox": "", "aliases": []},
            {"id": 3, "name": "欠けた月のメルセデス～長い副題～", "name_cn": "残月下的梅赛德斯", "date": "2027-01-10", "platform": 1, "infobox": "", "aliases": []},
            {"id": 4, "name": "SEKIRO: NO DEFEAT", "name_cn": "只狼", "date": "2026-09-04", "platform": 3, "infobox": "", "aliases": []},
            {"id": 5, "name": "SEKIRO: NO DEFEAT", "name_cn": "只狼 TV版", "date": "", "platform": 1, "infobox": "", "aliases": []},
        ]
        db_rows = [
            ("世界最高の暗殺者、異世界貴族に転生する 2期", None, None, "2027-01-31", None, "TVA", None, None),
            ("欠けた月のメルセデス", None, None, "2027-01-10 16:30:00", None, "TVA", None, None),
            ("SEKIRO: NO DEFEAT TV版", None, None, "2027-01-31", None, "TVA", None, None),
        ]
        proposals, no_match = generate_proposals(db_rows, subjects)
        self.assertEqual(len(no_match), 0)
        self.assertEqual(proposals[0]["bgm_id"], 2)
        self.assertEqual(proposals[1]["bgm_id"], 3)
        self.assertEqual(proposals[2]["bgm_id"], 5)

    def test_stored_bgm_id_and_episode_extraction(self) -> None:
        subjects = [
            {
                "id": 9999,
                "name": "別名タイトル",
                "name_cn": "测试存储ID",
                "date": "2026-10-01",
                "platform": 1,
                "eps": 12,
                "infobox": "",
                "aliases": [],
            }
        ]
        db_rows = [
            ("完全不同的标题", None, None, "2026-10-01 23:00:00", None, "TVA", None, None, 9999, None),
        ]
        proposals, no_match = generate_proposals(db_rows, subjects)
        self.assertEqual(len(no_match), 0)
        self.assertEqual(proposals[0]["match"], "stored-id")
        self.assertEqual(proposals[0]["new_bgm_id"], "")
        self.assertEqual(proposals[0]["new_episode"], 12)


if __name__ == "__main__":
    unittest.main()
