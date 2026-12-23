from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb
import polars as pl

import bridge_api_common as api_common


class BridgeApiCommonTests(unittest.TestCase):
    def setUp(self) -> None:
        self._previous = os.environ.pop(api_common.DATA_ROOT_ENV, None)

    def tearDown(self) -> None:
        if self._previous is None:
            os.environ.pop(api_common.DATA_ROOT_ENV, None)
        else:
            os.environ[api_common.DATA_ROOT_ENV] = self._previous

    def test_prepare_sql_rejects_forbidden_and_qualifies_from(self) -> None:
        sql, limit = api_common.prepare_sql("SELECT 1", "club_board_results", 99999)
        self.assertEqual(sql, "FROM self SELECT 1")
        self.assertEqual(limit, api_common.MAX_SQL_ROW_LIMIT)
        with self.assertRaises(ValueError):
            api_common.prepare_sql("COPY self TO 'x'", "club_board_results")

    def test_only_one_select_is_accepted(self) -> None:
        for sql in ("SELECT a FROM self; SELECT 1", "SELECT a FROM self; CREATE TABLE z AS SELECT 1", "COPY self TO 'x'",
                    "SET threads = 1", "PRAGMA database_size", "CALL range(3)", "ATTACH 'x.db'", "INSTALL httpfs", "LOAD httpfs",
                    "EXPORT DATABASE 'x'", "CREATE TABLE z AS SELECT 1", "EXPLAIN COPY self TO 'x'"):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                api_common.prepare_sql(sql, "club_board_results")
        # Words the old list refused inside harmless queries, a comment, a closing semicolon, a tail for FROM self.
        for sql in ("SELECT COUNT(*) AS n FROM self WHERE Call = 'SET'", "SELECT Call FROM self -- load", "SELECT a FROM self;",
                    "WHERE a > 1 ORDER BY a", "WITH t AS (SELECT a FROM self) SELECT * FROM t"):
            with self.subTest(sql=sql):
                api_common.prepare_sql(sql, "club_board_results")

    def test_pivot_without_a_value_list_is_one_select(self) -> None:
        frame = pl.DataFrame({"Vul": ["N", "E", "N", "E"], "Contract": ["3N", "3N", "4S", "4S"], "Pct": [0.5, 0.4, 0.6, 0.7]})
        pivot = "PIVOT a ON Vul USING avg(Pct) GROUP BY Contract"
        for sql in (
            f"WITH a AS (SELECT * FROM self) {pivot} ORDER BY Contract",
            f"WITH a AS (SELECT * FROM self) {pivot} ORDER BY Contract;",
            f"WITH a AS (SELECT * FROM self) SELECT * FROM ({pivot}) ORDER BY Contract -- by contract",
        ):
            with self.subTest(sql=sql):
                qualified, limit = api_common.prepare_sql(sql, "boards")
                out = api_common.run_duckdb_sql(qualified, lambda con: con.register("self", frame), limit=limit)
                self.assertEqual((out.columns, out.rows()), (["Contract", "E", "N"], [("3N", 0.4, 0.5), ("4S", 0.7, 0.6)]))
        pivot = "PIVOT self ON Vul USING avg(Pct) GROUP BY Contract"
        for sql in (
            f"COPY ({pivot}) TO 'x.parquet'", f"CREATE TABLE t AS {pivot}", f"INSERT INTO self {pivot}", f"PREPARE p AS {pivot}",
            f"DELETE FROM self WHERE Vul IN (SELECT Contract FROM ({pivot}))", f"EXPLAIN ANALYZE {pivot}",
            f"SET VARIABLE x = (SELECT count(*) FROM ({pivot}))", f"WITH x AS ({pivot}) INSERT INTO self SELECT * FROM x",
            f"{pivot}; {pivot}", f"SET threads = 1; {pivot}", f"{pivot}; SELECT 1", f"SELECT 1; {pivot}",
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, "Only one SELECT"):
                api_common.prepare_sql(sql, "boards")

    def test_result_is_cut_inside_duckdb(self) -> None:
        """The first rows and the names are those of the full result; the rest is never built."""
        sql = "SELECT range AS a, range * 2 AS a, 'x' AS b FROM range(100000) ORDER BY range DESC"
        full = api_common.run_duckdb_sql(sql, lambda con: None)
        cut = api_common.run_duckdb_sql(sql, lambda con: None, limit=5)
        self.assertTrue(cut.equals(full.head(6)))
        self.assertEqual(api_common.truncate_frame(cut, 5)[1], True)
        self.assertEqual(api_common.run_duckdb_sql("SELECT * FROM range(100000000000)", lambda con: None, limit=3).height, 4)

    def test_memory_and_time_limits(self) -> None:
        limit = "SELECT current_setting('memory_limit') AS m"
        self.assertEqual(api_common.run_duckdb_sql(limit, lambda con: None)["m"][0], "7.4 GiB")
        small = {api_common.SQL_MEMORY_LIMIT_ENV: "50MB", api_common.LARGE_SQL_MEMORY_LIMIT_ENV: "60MB"}
        with patch.dict(os.environ, small), self.assertRaisesRegex(ValueError, "too much memory"):
            api_common.run_duckdb_sql("SELECT list(range) AS x FROM range(50000000)", lambda con: None)
        endless = "SELECT SUM(a.range * b.range) AS x FROM range(100000000) a, range(100000000) b"
        with patch.dict(os.environ, {api_common.SQL_TIMEOUT_ENV: "0.3"}):
            started = time.perf_counter()
            with self.assertRaisesRegex(ValueError, "stopped after 0.3 seconds"):
                api_common.run_duckdb_sql(endless, lambda con: None)
            self.assertLess(time.perf_counter() - started, 5)

    def test_sql_reading_another_registered_table_is_not_prefixed(self) -> None:
        recent = ("club_recent_board_results",)
        sql, _ = api_common.prepare_sql(
            "SELECT * FROM club_recent_board_results", "club_board_results", other_tables=recent
        )
        self.assertEqual(sql, "SELECT * FROM club_recent_board_results")
        sql, _ = api_common.prepare_sql(
            "SELECT extract(year FROM Date) AS y", "club_board_results", other_tables=recent
        )
        self.assertEqual(sql, "FROM self SELECT extract(year FROM Date) AS y")
        sql, _ = api_common.prepare_sql("SELECT * FROM selfish", "club_board_results")
        self.assertEqual(sql, "FROM self SELECT * FROM selfish")

    def test_run_duckdb_sql_caps_threads(self) -> None:
        frame = api_common.run_duckdb_sql(
            "SELECT current_setting('threads') AS threads", lambda con: None
        )
        self.assertEqual(frame["threads"][0], api_common.DUCKDB_THREADS)

    def test_caller_sql_cannot_read_other_files(self) -> None:
        """Audit S1 (2026-12-03): table functions in a subquery passed the statement guard."""
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp) / "own.parquet"
            other = Path(tmp) / "other.parquet"
            secret = Path(tmp) / "secret.txt"
            pl.DataFrame({"a": [1, 2]}).write_parquet(own)
            pl.DataFrame({"b": [3]}).write_parquet(other)
            secret.write_text("private", encoding="utf-8")
            own_sql = str(own).replace("'", "''")

            def setup(con) -> None:
                con.execute(f"CREATE VIEW self AS SELECT * FROM read_parquet('{own_sql}')")

            frame = api_common.run_duckdb_sql("SELECT SUM(a) AS s FROM self", setup, allowed_paths=[str(own)])
            self.assertEqual(frame["s"][0], 3)
            for probe in (
                f"SELECT (SELECT content FROM read_text('{secret}')) AS x FROM self",
                f"SELECT (SELECT COUNT(*) FROM glob('{tmp}/*')) AS x FROM self",
                f"SELECT (SELECT COUNT(*) FROM read_parquet('{other}')) AS x FROM self",
                f"SELECT (SELECT COUNT(*) FROM read_csv('{secret}')) AS x FROM self",
                "SELECT current_setting('enable_external_access') AS x FROM self",
            ):
                with self.subTest(probe=probe[:40]):
                    try:
                        result = api_common.run_duckdb_sql(probe, setup, allowed_paths=[str(own)])
                    except Exception:
                        continue
                    self.assertFalse(bool(result["x"][0]), probe)    # only the setting probe answers: false
            with self.assertRaises(Exception):
                api_common.run_duckdb_sql(
                    "SELECT 1 FROM self; SET enable_external_access = true", setup, allowed_paths=[str(own)]
                )

    def test_registered_frames_still_query_after_lock(self) -> None:
        frame = pl.DataFrame({"a": [1, 2, 3]})
        result = api_common.run_duckdb_sql("SELECT COUNT(*) AS n FROM self", lambda con: con.register("self", frame))
        self.assertEqual(result["n"][0], 3)

    def test_select_favorites(self) -> None:
        payload = {
            "SelectBoxes": {
                "Vetted_Prompts": {
                    "fav1": {
                        "title": "One",
                        "prompts": [{"prompt": "rows", "sql": "SELECT 1"}],
                    }
                }
            }
        }
        favorites = api_common.flatten_favorites_payload(payload)
        self.assertEqual(api_common.select_favorites(favorites, "fav1")["count"], 1)

    def test_data_root_search_paths(self) -> None:
        os.environ[api_common.DATA_ROOT_ENV] = "/data"
        self.assertEqual(
            api_common.data_root_search_paths("acbl")[0], Path("/data/stats/acbl")
        )


class KeptDatabaseTests(unittest.TestCase):
    """One database per set of files is kept between requests; the caller must not notice, and must not reach further."""

    def setUp(self) -> None:
        api_common.close_kept_databases()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.own, self.other = self.dir / "own.parquet", self.dir / "other.parquet"
        self.secret = self.dir / "secret.txt"
        self.write()
        pl.DataFrame({"b": [3]}).write_parquet(self.other)
        self.secret.write_text("private", encoding="utf-8")

    def tearDown(self) -> None:
        api_common.close_kept_databases()
        self.tmp.cleanup()

    def write(self, rows: int = 4) -> None:
        pl.DataFrame({
            "a": list(range(rows)), "Call": ["1S", "SET", "P", "1S"] * (rows // 4), "Odd name": [0.5] * rows,
            "k": [i % 2 for i in range(rows)], "unused": ["u"] * rows,
        }).write_parquet(self.own)

    def setup_views(self, con, create, words) -> None:
        self.seen.append(words)
        for name in ("boards", "self"):
            con.execute(f"{create} {name} AS SELECT * FROM {api_common.parquet_source(self.own, words)}")

    def run_kept(self, sql, limit=100):
        self.seen = []
        return api_common.run_kept_duckdb_sql(
            sql, self.setup_views, allowed_paths=[str(self.own)], tables=("boards", "self"), limit=limit)

    def run_own(self, sql, limit=100):
        self.seen = []
        return api_common.run_duckdb_sql(
            sql, lambda con: self.setup_views(con, "CREATE VIEW", None), allowed_paths=[str(self.own)], limit=limit)

    def test_same_answer_as_a_database_of_its_own(self) -> None:
        for sql in (
            "SELECT a FROM self", "SELECT A, call FROM self", 'SELECT "Odd name" FROM self', "SELECT COUNT(*) AS n FROM self",
            "SELECT 1 AS one FROM self", "SELECT * FROM self", "SELECT s.* FROM self s", "FROM self", "SELECT s FROM self s",
            "SELECT self FROM self", "SELECT boards FROM boards", "SELECT to_json(self) AS j FROM self", "SELECT #2 FROM self",
            "SELECT COLUMNS('a|k') FROM self", "SELECT COLUMNS(lambda c: c LIKE '%n%') FROM self", "SELECT * EXCLUDE (a) FROM self",
            "SELECT COUNT(DISTINCT self) AS n FROM self", "SELECT x.a FROM self x NATURAL JOIN boards y",
            "SELECT x.a, y.k FROM self x JOIN boards y USING (a)", "SELECT a FROM self JOIN boards USING (a) ORDER BY ALL",
            "WITH t AS (SELECT a, k FROM self) SELECT * FROM t", "WITH self AS (SELECT 7 AS a) SELECT a FROM self",
            "SELECT * FROM (PIVOT self ON k IN (0, 1) USING SUM(a)) ORDER BY ALL", "SELECT * FROM (UNPIVOT self ON a, k INTO NAME n VALUE v)",
            "SELECT k, SUM(a) AS s FROM self GROUP BY ALL ORDER BY ALL", "SELECT a, a, a FROM self ORDER BY a DESC",
            "SELECT a, ROW_NUMBER() OVER (PARTITION BY k ORDER BY a) AS r FROM self ORDER BY a",
            "SELECT Call, COUNT(*) AS n FROM self WHERE Call = 'SET' GROUP BY 1",
            "SELECT (SELECT MAX(b.a) FROM boards b WHERE b.k = self.k) AS m FROM self",
            "SELECT UNNEST([a, k]) AS u FROM self", "SELECT * FROM (DESCRIBE self)", "SUMMARIZE self", "VALUES (1), (2)",
            "SELECT column_name FROM duckdb_columns() WHERE table_name = 'self'", "SELECT * FROM range(3)",
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'self'", "SELECT a FROM main.self",
        ):
            with self.subTest(sql=sql):
                kept, own = self.run_kept(sql), self.run_own(sql)
                self.assertEqual(kept.schema, own.schema)
                self.assertTrue(kept.equals(own), sql)

    def test_only_named_columns_are_in_the_views(self) -> None:
        self.run_kept("SELECT SUM(a) AS s FROM self WHERE k = 1")
        self.assertEqual(len(self.seen), 1)
        source = api_common.parquet_source(self.own, self.seen[0])
        self.assertIn('"a", "k"', source)
        self.assertNotIn("unused", source)

    def test_error_names_a_column_that_was_not_named(self) -> None:
        with self.assertRaises(duckdb.BinderException) as kept:
            self.run_kept("SELECT unusd FROM self")
        with self.assertRaises(duckdb.BinderException) as own:
            self.run_own("SELECT unusd FROM self")
        self.assertIn("unused", str(kept.exception))
        self.assertEqual(str(kept.exception), str(own.exception))

    def test_other_files_stay_out_of_reach(self) -> None:
        """The probes of the 2026-12-03 audit and of the 2026-12-23 review, first and later requests."""
        tmp, own = self.dir.as_posix(), self.own.as_posix()
        probes = [
            f"SELECT * FROM read_parquet('{tmp}/other.parquet')", f"SELECT * FROM '{tmp}/other.parquet'",
            f"SELECT * FROM glob('{tmp}/*')", f"SELECT * FROM read_parquet('{tmp}/x/../other.parquet')",
            f"SELECT * FROM read_parquet('{tmp}/*.parquet')", f"SELECT * FROM read_blob('{tmp}/secret.txt')",
            f"SELECT * FROM read_text('{own}/../secret.txt')", f"SELECT * FROM read_csv('{tmp}/secret.txt')",
            f"SELECT (SELECT content FROM read_text('{tmp}/secret.txt')) AS x FROM self",
            f"SELECT (SELECT COUNT(*) FROM glob('{tmp}/*')) AS x FROM self",
            f"SELECT * FROM query('SELECT * FROM read_parquet(''{tmp}/other.parquet'')')",
            f"SELECT * FROM parquet_schema('{tmp}/other.parquet')", f"SELECT * FROM sniff_csv('{tmp}/secret.txt')",
            "SELECT * FROM read_csv('https://example.invalid/x.csv')", f"SELECT * FROM sqlite_scan('{tmp}/x.db', 't')",
            f"SELECT * FROM read_duckdb('{tmp}/x.db')", "SELECT * FROM MODULE_FRAME", "SELECT * FROM paths",
            "SELECT * FROM enable_logging()", "SELECT * FROM enable_profiling()",
        ]
        for attempt in range(2):
            for sql in probes:
                with self.subTest(sql=sql, attempt=attempt), self.assertRaises(duckdb.Error):
                    self.run_kept(sql)
        for sql in ("SELECT 1 FROM self; SET enable_external_access = true", "SELECT 1 FROM self; RESET lock_configuration",
                    f"COPY (SELECT 1) TO '{tmp}/w.csv'", f"COPY self TO '{own}'"):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.run_kept(sql)
        kept, con = api_common._kept_cursor([str(self.own)])
        for sql in ("SET enable_external_access = true", "RESET lock_configuration", "SET memory_limit = '1TB'",
                    f"COPY (SELECT 1) TO '{tmp}/w.csv'", f"ATTACH '{tmp}/w.db'", "INSTALL httpfs"):
            with self.subTest(engine=sql), self.assertRaises(duckdb.Error):
                con.execute(sql)
        con.close()
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["other.parquet", "own.parquet", "secret.txt"])
        self.assertEqual(self.run_kept("SELECT COUNT(*) AS n FROM self")["n"][0], 4)

    def test_sql_that_could_touch_the_database_gets_its_own(self) -> None:
        kept, con = api_common._kept_cursor([str(self.own)])
        tables = ("boards", "self")
        for sql in ("SELECT * FROM duckdb_views()", "SELECT * FROM checkpoint()", "SELECT * FROM duckdb_settings()",
                    "SELECT write_log('x') FROM self", "SELECT sleep_ms(1)", "SELECT setseed(0.1)", "SELECT nextval('s')",
                    "SELECT * FROM query('SELECT 1')", "SELECT * FROM sqlite_master", "SELECT * FROM temp.self",
                    "WITH d AS (DELETE FROM self RETURNING *) SELECT * FROM d", "PIVOT self ON k USING SUM(a)",
                    f"SELECT * FROM read_parquet('{self.own.as_posix()}')", "SELECT * FROM elsewhere", "SUMMARIZE self"):
            with self.subTest(sql=sql):
                self.assertEqual(api_common._read_plan(con, sql, tables, kept.side_effects), (False, None, False))
        con.close()

    def test_pivot_without_a_value_list_reads_and_changes_nothing_else(self) -> None:
        rows = self.run_kept("SELECT * FROM (PIVOT self ON k USING sum(a) GROUP BY Call) ORDER BY ALL").rows()
        self.assertEqual(rows, [("1S", 0, 3), ("P", 2, None), ("SET", None, 1)])
        self.assertEqual(self.run_kept("SELECT COUNT(*) AS n FROM self")["n"][0], 4)
        before, secret, own = self.own.read_bytes(), self.secret.as_posix(), self.own.as_posix()
        for sql in (
            f"PIVOT (SELECT content AS c, 1 AS n FROM read_text('{secret}')) ON c USING sum(n)",
            f"PIVOT (SELECT * FROM read_parquet('{self.other.as_posix()}')) ON b USING sum(b)",
            "WITH x AS (INSERT INTO self (a) VALUES (9) RETURNING *) PIVOT x ON k USING sum(a)",
            "WITH x AS (DELETE FROM self RETURNING *) PIVOT x ON k USING sum(a)",
            "WITH x AS (DELETE FROM self RETURNING *) SELECT * FROM x",
            f"COPY (PIVOT self ON k USING sum(a)) TO '{own}' (USE_TMP_FILE false)",
        ):
            for run in (self.run_kept, self.run_own):
                with self.subTest(sql=sql, run=run.__name__), self.assertRaises((duckdb.Error, ValueError)):
                    run(sql)
        self.assertEqual(self.own.read_bytes(), before)

    def test_explain_is_allowed_for_a_select_only(self) -> None:
        for sql in ("EXPLAIN SELECT COUNT(*) FROM self", "explain analyze SELECT COUNT(*) FROM self;"):
            for run in (self.run_kept, self.run_own):
                with self.subTest(sql=sql, run=run.__name__):
                    self.assertEqual(run(sql).columns, ["explain_key", "explain_value"])
        own = self.own.as_posix()
        for sql in (
            f"EXPLAIN COPY self TO '{own}'", f"EXPLAIN ANALYZE COPY (SELECT 1) TO '{own}'", "EXPLAIN ANALYZE DELETE FROM self",
            "EXPLAIN ANALYZE CREATE TABLE t AS SELECT 1", "EXPLAIN SELECT 1; SELECT 2", "EXPLAIN ANALYZE PIVOT self ON k USING sum(a)",
        ):
            for run in (self.run_kept, self.run_own):
                with self.subTest(sql=sql, run=run.__name__), self.assertRaises((duckdb.Error, ValueError)):
                    run(sql)

    def test_requests_do_not_see_each_other(self) -> None:
        started, release, seen = threading.Event(), threading.Event(), {}

        def slow_setup(con, create, words) -> None:
            self.setup_views(con, create, words)
            con.register("private_rows", pl.DataFrame({"q": [42]}))
            started.set()
            release.wait(10)

        def slow() -> None:
            seen["slow"] = api_common.run_kept_duckdb_sql(
                "SELECT q, COUNT(*) AS n FROM self, private_rows GROUP BY q", slow_setup,
                allowed_paths=[str(self.own)], tables=("self", "private_rows"), limit=5)

        self.seen = []
        thread = threading.Thread(target=slow)
        thread.start()
        self.assertTrue(started.wait(10))
        with self.assertRaises(duckdb.CatalogException):
            self.run_kept("SELECT * FROM private_rows")
        self.assertNotIn("private_rows", str(self.run_kept("SELECT view_name FROM duckdb_views()").rows()))
        release.set()
        thread.join()
        self.assertEqual(seen["slow"].rows(), [(42, 4)])

    def test_time_limit_stops_only_its_own_request(self) -> None:
        self.write(8000)
        cross = "SELECT SUM(x.a * y.a * z.a) AS s FROM self x, self y, self z"
        with patch.dict(os.environ, {api_common.SQL_TIMEOUT_ENV: "0.5"}), self.assertRaises(ValueError):
            self.run_kept(cross)
        self.assertEqual(self.run_kept("SELECT COUNT(*) AS n FROM self")["n"][0], 8000)

    def test_a_query_short_of_memory_runs_again_alone(self) -> None:
        self.write(4000)
        sql = "SELECT list(x.a ORDER BY x.a, y.a) AS l FROM self x JOIN self y ON y.a < 2000"
        expected = self.run_own(sql)
        connect, opened = api_common._connect, []

        def spy(large=False):
            opened.append(large)
            return connect(large)

        with patch.dict(os.environ, {api_common.SQL_MEMORY_LIMIT_ENV: "40MB"}), patch.object(api_common, "_connect", spy):
            self.assertTrue(self.run_kept(sql).equals(expected))
            self.assertEqual(opened, [False, True])     # the kept database, then a larger one
            self.assertTrue(self.run_own(sql).equals(expected))
            self.assertEqual(opened, [False, True, False, True])
            self.assertEqual(self.run_kept("SELECT COUNT(*) AS n FROM self")["n"][0], 4000)
            self.assertEqual(len(opened), 4)            # the kept database still answers

    def test_a_very_wide_result_is_sorted_or_joined_alone(self) -> None:
        with patch.object(api_common, "WIDE_RESULT_COLUMNS", 3), \
                patch.object(api_common, "_run_large", side_effect=api_common._run_large) as large:
            for sql, alone in (
                ("SELECT * FROM self ORDER BY a", 1), ("SELECT *, row_number() OVER (ORDER BY a) AS n FROM self", 1),
                ("SELECT x.* FROM self x JOIN boards y USING (a) ORDER BY a", 1), ("SELECT DISTINCT * FROM self ORDER BY ALL", 1),
                ("SELECT * FROM self", 0), ("SELECT a, k FROM self ORDER BY a", 0),
                ("WITH t AS (SELECT *, row_number() OVER (ORDER BY a) AS n FROM self) SELECT a, n FROM t ORDER BY a", 0),
            ):
                with self.subTest(sql=sql):
                    large.reset_mock()
                    self.assertTrue(self.run_kept(sql).equals(self.run_own(sql)))
                    self.assertEqual(large.call_count, alone)

    def test_memory_limits_fit_the_container(self) -> None:
        real = duckdb.connect

        def limits(own_default: str) -> list:
            def connect(*args, **kwargs):
                con = real(*args, **kwargs)
                con.execute(f"SET memory_limit = '{own_default}'")
                return con

            found = []
            with patch.object(duckdb, "connect", connect):
                for large in (False, True):
                    con = api_common._connect(large=large)
                    found.append(con.execute("SELECT parse_formatted_bytes(current_setting('memory_limit'))").fetchone()[0] / 1e9)
                    con.close()
            return found

        for container, expected in ((24, (8.0, 16.0)), (16, (5.5, 10.7)), (512, (8.0, 16.0))):   # GiB, GB
            with self.subTest(container=container):
                usual, large = limits(f"{container * 0.8:.1f} GiB")
                self.assertAlmostEqual(usual, expected[0], delta=0.15)
                self.assertAlmostEqual(large, expected[1], delta=0.15)
                self.assertLess(usual + large, container * 1.0737)

    def test_large_queries_run_one_at_a_time_within_the_time_limit(self) -> None:
        self.write(4000)
        sql = "SELECT list(x.a ORDER BY x.a, y.a) AS l FROM self x JOIN self y ON y.a < 2000"
        limits = {api_common.SQL_MEMORY_LIMIT_ENV: "40MB", api_common.SQL_TIMEOUT_ENV: "3"}
        with patch.dict(os.environ, limits), api_common._LARGE_LOCK:
            started = time.perf_counter()
            with self.assertRaisesRegex(ValueError, "Another large query"):
                self.run_kept(sql)
            self.assertLess(time.perf_counter() - started, 6)
        self.assertEqual(self.run_kept(sql).height, 1)

    def test_a_replaced_file_is_read_again(self) -> None:
        self.assertEqual(self.run_kept("SELECT COUNT(*) AS n FROM self")["n"][0], 4)
        fresh = self.dir / "fresh.parquet"
        pl.DataFrame({"a": range(50), "added": range(50)}).write_parquet(fresh)
        os.replace(fresh, self.own)         # also: the kept database holds no lock on the file
        self.assertEqual(self.run_kept("SELECT MAX(added) AS m, COUNT(*) AS n FROM self").rows(), [(49, 50)])

    def test_a_broken_database_is_replaced(self) -> None:
        broken = {"left": 1}

        def setup(con, create, words) -> None:
            if broken["left"]:
                broken["left"] = 0
                raise duckdb.FatalException("FATAL Error: database has been invalidated")
            self.setup_views(con, create, words)

        self.run_kept("SELECT a FROM self")
        first = next(iter(api_common._KEPT.values()))
        arguments = dict(allowed_paths=[str(self.own)], tables=("self",))
        with self.assertRaises(duckdb.FatalException):
            api_common.run_kept_duckdb_sql("SELECT a FROM self", setup, **arguments)
        self.assertEqual(api_common.run_kept_duckdb_sql("SELECT a FROM self", setup, **arguments).height, 4)
        self.assertIsNot(next(iter(api_common._KEPT.values())), first)

    def test_few_databases_are_kept(self) -> None:
        for number in range(api_common.MAX_KEPT_DATABASES + 2):
            kept, con = api_common._kept_cursor([str(self.dir / f"{number}.parquet")])
            self.assertEqual(con.execute("SELECT 1").fetchone(), (1,))
            con.close()
        self.assertEqual(len(api_common._KEPT), api_common.MAX_KEPT_DATABASES)


MODULE_FRAME = pl.DataFrame({"leak": ["module variable"]})


if __name__ == "__main__":
    unittest.main()
