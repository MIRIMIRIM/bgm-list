import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from anilist_audit import (  # noqa: E402
    audit_rows,
    compare_official_site,
    compare_official_twi,
    compare_title_eng,
    extract_official_site,
    extract_official_twitter,
    extract_x_handle,
)


class AniListAuditTests(unittest.TestCase):
    def test_extract_official_site_prefers_japanese_and_skips_disabled(self) -> None:
        links = [
            {"site": "Official Site", "url": "https://dead.jp/", "language": "Japanese", "isDisabled": True},
            {"site": "Official Site", "url": "https://frieren-en.example.com/", "language": "English", "isDisabled": False},
            {"site": "Official Site", "url": "https://frieren-anime.jp/", "language": "Japanese", "isDisabled": False},
            {"site": "Crunchyroll", "url": "https://www.crunchyroll.com/frieren", "language": None, "isDisabled": False},
        ]
        url, lang = extract_official_site(links, "JP")
        self.assertEqual(url, "https://frieren-anime.jp/")
        self.assertEqual(lang, "Japanese")

        only_en = [
            {"site": "Official Site", "url": "https://us.example.com/", "language": "English", "isDisabled": False},
        ]
        url2, lang2 = extract_official_site(only_en, "JP")
        self.assertEqual(url2, "https://us.example.com/")
        self.assertEqual(lang2, "English")
        status, fill = compare_official_site("", url2, lang2, "JP")
        self.assertEqual(status, "non_jp_only")
        self.assertEqual(fill, "")

    def test_extract_official_twitter_canonicalizes_and_prefers_jp(self) -> None:
        links = [
            {"site": "Twitter", "url": "https://twitter.com/anime_en", "language": "English", "isDisabled": False},
            {"site": "Twitter", "url": "https://twitter.com/anime_frieren?s=20", "language": "Japanese", "isDisabled": False},
            {"site": "Twitter", "url": "https://x.com/anime_frieren/status/12345", "language": "Japanese", "isDisabled": False},
        ]
        url, lang = extract_official_twitter(links, "JP")
        self.assertEqual(url, "https://x.com/anime_frieren")
        self.assertEqual(lang, "Japanese")

        # Untagged EN handle vs untagged JP handle
        untagged = [
            {"site": "Twitter", "url": "https://twitter.com/show_en", "language": None, "isDisabled": False},
            {"site": "Twitter", "url": "https://twitter.com/show_pr", "language": None, "isDisabled": False},
        ]
        url2, _ = extract_official_twitter(untagged, "JP")
        self.assertEqual(url2, "https://x.com/show_pr")

        self.assertIsNone(extract_x_handle("https://x.com/anime_frieren/status/12345"))
        self.assertIsNone(extract_x_handle("https://x.com/hashtag/frieren"))
        self.assertEqual(extract_x_handle("@Anime_Frieren"), "Anime_Frieren")

    def test_compare_title_eng_cases(self) -> None:
        self.assertEqual(
            compare_title_eng("葬送のフリーレン", "葬送的芙莉莲", "", "Frieren: Beyond Journey’s End", "Sousou no Frieren"),
            ("missing_in_db", "Frieren: Beyond Journey’s End"),
        )
        self.assertEqual(
            compare_title_eng(
                "葬送のフリーレン",
                "葬送的芙莉莲",
                "Frieren: Beyond Journey's End",
                "Frieren: Beyond Journey’s End",
                "Sousou no Frieren",
            ),
            ("match", ""),
        )
        self.assertEqual(
            compare_title_eng(
                "葬送のフリーレン",
                "葬送的芙莉莲",
                "Sousou no Frieren",
                "Frieren: Beyond Journey’s End",
                "Sousou no Frieren",
            ),
            ("romaji_instead_of_eng", ""),
        )
        self.assertEqual(
            compare_title_eng("葬送のフリーレン", "葬送的芙莉莲", "Sousou no Frieren", "", "Sousou no Frieren"),
            ("match_romaji", ""),
        )
        self.assertEqual(
            compare_title_eng("Foo", "", "Foo", "Foo", "Foo"),
            ("dup_of_ja", ""),
        )
        self.assertEqual(
            compare_title_eng("Foo", "", "", "Foo", "Foo"),
            ("al_same_as_db_title", ""),
        )
        self.assertEqual(
            compare_title_eng("Foo", "", "Wrong Title", "Right Title", "Foo"),
            ("diff", ""),
        )

    def test_compare_official_site_and_twi(self) -> None:
        self.assertEqual(
            compare_official_site("http://www.frieren-anime.jp", "https://frieren-anime.jp/", "Japanese", "JP"),
            ("match_norm", ""),
        )
        self.assertEqual(
            compare_official_site("https://frieren-anime.jp/", "https://frieren-anime.jp/season2/", "Japanese", "JP"),
            ("same_domain_diff_path", ""),
        )
        self.assertEqual(
            compare_official_site("https://old-site.jp/", "https://new-site.jp/", "Japanese", "JP"),
            ("diff_domain", ""),
        )
        self.assertEqual(
            compare_official_site("2020/7/29", "https://frieren-anime.jp/", "Japanese", "JP"),
            ("invalid_in_db", "https://frieren-anime.jp/"),
        )
        self.assertEqual(
            compare_official_twi("https://twitter.com/Anime_Frieren?s=20", "https://x.com/anime_frieren", "Japanese", "JP"),
            ("match", ""),
        )
        self.assertEqual(
            compare_official_twi("@other_handle", "https://x.com/anime_frieren", "Japanese", "JP"),
            ("diff_handle", ""),
        )

    def test_audit_rows_matching_and_high_conf_filtering(self) -> None:
        media = [
            {
                "id": 154587,
                "idMal": 52991,
                "format": "TV",
                "status": "FINISHED",
                "countryOfOrigin": "JP",
                "startDate": {"year": 2023, "month": 9, "day": 29},
                "title": {
                    "native": "葬送のフリーレン",
                    "romaji": "Sousou no Frieren",
                    "english": "Frieren: Beyond Journey's End",
                },
                "synonyms": [],
                "externalLinks": [
                    {"site": "Official Site", "url": "https://frieren-anime.jp/", "language": "Japanese", "isDisabled": False},
                    {"site": "Twitter", "url": "https://twitter.com/anime_frieren", "language": "Japanese", "isDisabled": False},
                ],
            },
            {
                "id": 182255,
                "idMal": 59978,
                "format": "TV",
                "status": "NOT_YET_RELEASED",
                "countryOfOrigin": "JP",
                "startDate": {"year": 2026, "month": 1, "day": None},
                "title": {
                    "native": "葬送のフリーレン 第2期",
                    "romaji": "Sousou no Frieren 2nd Season",
                    "english": "Frieren: Beyond Journey's End Season 2",
                },
                "synonyms": [],
                "externalLinks": [
                    {"site": "Official Site", "url": "https://frieren-anime.jp/", "language": "Japanese", "isDisabled": False},
                    {"site": "Twitter", "url": "https://x.com/anime_frieren", "language": "Japanese", "isDisabled": False},
                ],
            },
        ]
        db_rows = [
            # Empty fields -> high-confidence fill
            ("葬送のフリーレン", "葬送的芙莉莲", "", "2023-09-29 21:00:00", "TVA", "", ""),
            # TBA 2099 season 2 with matching site/twi, romaji in title_eng -> issue, not high-conf fill
            ("葬送のフリーレン 2期", "葬送的芙莉莲 第二季", "Sousou no Frieren 2nd Season", "2099-12-31", "TVA", "http://frieren-anime.jp", "@anime_frieren"),
        ]
        all_rows, issues, high_conf = audit_rows(db_rows, media)
        self.assertEqual(len(all_rows), 2)
        self.assertEqual(all_rows[0]["anilist_id"], "154587")
        self.assertEqual(all_rows[0]["title_eng_status"], "missing_in_db")
        self.assertEqual(all_rows[0]["site_status"], "missing_in_db")
        self.assertEqual(all_rows[0]["twi_status"], "missing_in_db")

        self.assertEqual(all_rows[1]["anilist_id"], "182255")
        self.assertEqual(all_rows[1]["title_eng_status"], "romaji_instead_of_eng")
        self.assertEqual(all_rows[1]["site_status"], "match_norm")
        self.assertEqual(all_rows[1]["twi_status"], "match")

        self.assertEqual(len(issues), 2)
        self.assertEqual(len(high_conf), 1)
        self.assertEqual(high_conf[0]["db_title"], "葬送のフリーレン")
        self.assertEqual(high_conf[0]["new_title_eng"], "Frieren: Beyond Journey's End")
        self.assertEqual(high_conf[0]["new_official_site"], "https://frieren-anime.jp/")
        self.assertEqual(high_conf[0]["new_official_twi"], "https://x.com/anime_frieren")


if __name__ == "__main__":
    unittest.main()
