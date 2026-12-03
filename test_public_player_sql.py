"""Audit 2026-12-03 S5 re-test: with public=true, SQL on player_info reaches only the seven public columns."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import polars as pl

import bridgestatslib as lib


class PublicPlayerSqlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "acbl_player_info.parquet"
        pl.DataFrame({
            "acbl_number": [1, 2], "first_name": ["A", "B"], "last_name": ["X", "Y"], "city": ["c", "d"],
            "state": ["FL", "NY"], "club": [10, 20], "rank_description": ["Club Master", "Life Master"],
            "zip_code": ["33301", "10001"], "dues_status": ["paid", "due"], "paid_thru": ["2027", "2026"],
        }).write_parquet(self.path)
        self.patch = patch.object(lib, "resolve_source_path", return_value=self.path)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()

    def test_private_columns_are_out_of_reach(self) -> None:
        path = str(self.path).replace("\\", "/")
        for sql in (
            f"SELECT (SELECT p.zip_code FROM read_parquet('{path}') p WHERE p.acbl_number = self.acbl_number LIMIT 1) AS z FROM self",
            f"SELECT (SELECT COUNT(*) FROM parquet_schema('{path}')) AS n FROM self",
            "SELECT zip_code FROM self",
        ):
            with self.subTest(sql=sql[:50]):
                with self.assertRaises(Exception):
                    lib.run_sql(sql, "player_info", 5, public=True)
        view = lib.run_sql("SELECT (SELECT sql FROM duckdb_views() WHERE view_name = 'player_info' LIMIT 1) AS v FROM self",
                           "player_info", 1, public=True)
        self.assertNotIn(path, str(view["rows"]))
        self.assertEqual(lib.run_sql("SELECT * FROM self", "player_info", 5, public=True)["columns"],
                         list(lib.PUBLIC_PLAYER_COLUMNS))

    def test_internal_default_keeps_the_full_row(self) -> None:
        self.assertIn("zip_code", lib.run_sql("SELECT * FROM self", "player_info", 5)["columns"])


if __name__ == "__main__":
    unittest.main()
