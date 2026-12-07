import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import apply_plan as ap  # noqa: E402


class FakeCursor:
    def __init__(self, rows_by_title: dict[str, dict]) -> None:
        self.rows_by_title = rows_by_title
        self.executed: list[tuple[str, object]] = []
        self._last_rows: list[tuple] = []
        self.rowcount = 0

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: object = None) -> None:
        self.executed.append((sql, params))
        sql_up = sql.strip().upper()
        if sql_up.startswith("SELECT TITLE, BGM_ID, SYOBOI_TID FROM ANIME_LIST"):
            self._last_rows = [
                (t, r.get("bgm_id"), r.get("syoboi_tid"))
                for t, r in self.rows_by_title.items()
            ]
        elif sql_up.startswith("SELECT TITLE,"):
            titles = params[0]
            self._last_rows = []
            for t in titles:
                r = self.rows_by_title.get(t)
                if r is not None:
                    self._last_rows.append(
                        (t, *[r.get(c) for c in ap.ALL_VERIFY_COLS])
                    )
        elif sql_up.startswith("SELECT TIME_BEGIN FROM ANIME_LIST"):
            r = self.rows_by_title.get(params[0])
            self._last_rows = [(r["time_begin"],)] if r is not None else []
        elif sql_up.startswith("SELECT TITLE FROM ANIME_LIST"):
            titles = params[0]
            self._last_rows = [(t,) for t in titles if t in self.rows_by_title]
        elif sql_up.startswith("SELECT "):
            r = self.rows_by_title.get(params[0])
            self._last_rows = (
                [tuple(r.get(c) for c in ap.ALL_VERIFY_COLS)] if r is not None else []
            )
        elif sql_up.startswith("UPDATE "):
            self.rowcount = 1
        elif sql_up.startswith("INSERT INTO ANIME_LIST"):
            title = params["title"]
            if title not in self.rows_by_title:
                self.rows_by_title[title] = dict(params)
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif sql_up.startswith("DELETE "):
            title = params["t"]
            if title in self.rows_by_title and self.rows_by_title[title]["time_begin"] == params["tb"]:
                del self.rows_by_title[title]
                self.rowcount = 1
            else:
                self.rowcount = 0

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


class FakeConn:
    def __init__(self, rows_by_title: dict[str, dict]) -> None:
        self.cur = FakeCursor(rows_by_title)
        self.committed = False

    def __enter__(self) -> "FakeConn":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def cursor(self) -> FakeCursor:
        return self.cur

    def commit(self) -> None:
        self.committed = True


class ApplyPlanTests(unittest.TestCase):
    def test_dry_run_checks_int_and_replace_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "plan.tsv"
            plan.write_text(
                "db_title\told_time_begin\tnew_time_begin\tnew_episode\tnew_title_chi\told_official_twi\treplace_official_twi\n"
                "Demo\t2026-04-31\t2026-04-24\t12\t演示\t@demo_pr\thttps://x.com/demo_pr\n",
                encoding="utf-8-sig",
            )
            fake_rows = {
                "Demo": {
                    "time_begin": "2026-04-31",
                    "title_chi": "",
                    "title_eng": None,
                    "official_site": None,
                    "official_twi": "@demo_pr",
                    "atype": "TVA",
                    "source": None,
                    "studio": None,
                    "week": None,
                    "episode": None,
                    "duration": None,
                    "comm": None,
                }
            }
            conn = FakeConn(fake_rows)
            with mock.patch.object(ap, "connect_db", return_value=conn):
                res = ap.apply_plan(plan, Path("env.txt"), run=False)
            self.assertEqual(res["counts"]["episode"], 1)
            self.assertEqual(res["counts"]["title_chi"], 1)
            self.assertEqual(res["counts"]["replace_official_twi"], 1)
            self.assertEqual(res["counts"]["time_begin"], 1)
            self.assertEqual(res["skipped"], [])
            self.assertFalse(conn.committed)

    def test_run_uses_int_null_guard_and_old_value_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "plan.tsv"
            plan.write_text(
                "db_title\told_time_begin\tnew_episode\tnew_cour_type\told_official_site\treplace_official_site\told_official_twi\treplace_official_twi\n"
                "Demo\t2026-01-01\t1\t2cour\texample.jp\thttps://example.jp\t2020/5/27\t__NULL__\n",
                encoding="utf-8-sig",
            )
            fake_rows = {
                "Demo": {
                    "time_begin": "2026-01-01",
                    "title_chi": None,
                    "title_eng": None,
                    "official_site": "https://example.jp",
                    "official_twi": None,
                    "atype": "MOV",
                    "source": None,
                    "studio": None,
                    "week": None,
                    "episode": 1,
                    "duration": None,
                    "comm": None,
                    "cour_type": "2cour",
                }
            }
            conn = FakeConn(fake_rows)
            with mock.patch.object(ap, "connect_db", return_value=conn):
                ap.apply_plan(plan, Path("env.txt"), run=True)
            update_sqls = [sql for sql, _ in conn.cur.executed if sql.startswith("UPDATE")]
            self.assertTrue(any("episode IS NULL" in s and "episode = ''" not in s for s in update_sqls))
            self.assertTrue(any("cour_type IS NULL" in s and "cour_type = ''" not in s for s in update_sqls))
            self.assertTrue(any("btrim(official_site) = %(old_v)s" in s for s in update_sqls))
            self.assertTrue(any("btrim(official_twi) = %(old_v)s" in s for s in update_sqls))
            twi_params = [p for sql, p in conn.cur.executed if "official_twi" in sql and sql.startswith("UPDATE")]
            self.assertEqual(twi_params[0]["v"], None)
            self.assertTrue(conn.committed)

    def test_delete_requires_confirm_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            del_plan = Path(tmp) / "del.tsv"
            del_plan.write_text(
                "db_title\told_time_begin\tkeep_title\nDup\t2099-12-31\tOrig\n",
                encoding="utf-8-sig",
            )
            backup = Path(tmp) / "backup.json"
            backup.write_text(json.dumps([{"delete_title": "Dup"}]), encoding="utf-8")

            with self.assertRaises(SystemExit):
                ap.apply_delete_plan(del_plan, Path("env.txt"), backup_json=backup, run=True, confirm_delete=False)

            with self.assertRaises(SystemExit):
                ap.apply_delete_plan(del_plan, Path("env.txt"), backup_json=None, run=True, confirm_delete=True)

            conn = FakeConn({"Dup": {"time_begin": "2099-12-31"}})
            with mock.patch.object(ap, "connect_db", return_value=conn):
                res = ap.apply_delete_plan(del_plan, Path("env.txt"), backup_json=backup, run=True, confirm_delete=True)
            self.assertEqual(res["deleted"], 1)
            self.assertNotIn("Dup", conn.cur.rows_by_title)


if __name__ == "__main__":
    unittest.main()
