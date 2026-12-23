"""Shared FastAPI/SQL/favorites helpers. Domain handlers stay in each app.

Vendored from src/mlBridge/mlBridgeApiCommon.py. Do not import mlBridge here;
stats images clone only this repo (see test_imports).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set

DATA_ROOT_ENV = "DATA_ROOT"
CON_REGISTER_NAME = "self"
DEFAULT_SQL_ROW_LIMIT = 500
MAX_SQL_ROW_LIMIT = 2000
DUCKDB_THREADS = 8
SQL_MEMORY_LIMIT_ENV = "STATS_SQL_MEMORY_LIMIT"
DEFAULT_SQL_MEMORY_LIMIT = "8GB"
LARGE_SQL_MEMORY_LIMIT_ENV = "STATS_SQL_LARGE_MEMORY_LIMIT"
DEFAULT_LARGE_SQL_MEMORY_LIMIT = "16GB"     # for one query at a time, see _run_large
# Both defaults shrink in a small container: together they stay below its memory. Shares of DuckDB's own
# limit, which is 80% of the container's memory.
SQL_MEMORY_SHARE = 0.4
LARGE_SQL_MEMORY_SHARE = 0.78
WIDE_RESULT_COLUMNS = 1000      # a wider result that must be sorted, joined or ranked goes there at once
SQL_TIMEOUT_ENV = "STATS_SQL_TIMEOUT_S"
DEFAULT_SQL_TIMEOUT_S = 240     # the clients give up after 300
MAX_SQL_SPILL = "20GB"
MAX_KEPT_DATABASES = 3          # a board-results header holds 1.1 to 1.5 GB


def resolve_data_root(default: Optional[Path] = None) -> Optional[Path]:
    env = (os.environ.get(DATA_ROOT_ENV) or "").strip()
    if env:
        return Path(env)
    if default is not None:
        return default
    return None


def data_root_search_paths(organization: str) -> List[Path]:
    root = resolve_data_root()
    if root is None:
        return []
    org = organization.strip().lower()
    if org == "acbl":
        return [
            root / "stats" / "acbl",
            root / "_wslc_host" / "acbl-stage" / "club_results_parquet",
        ]
    if org == "ffbridge":
        return [
            root / "stats" / "ffbridge",
            root / "ffbridge",
        ]
    raise ValueError(f"Unknown organization {organization!r}")


def clamp_sql_limit(
    limit: Optional[int],
    default: int = DEFAULT_SQL_ROW_LIMIT,
    maximum: int = MAX_SQL_ROW_LIMIT,
) -> int:
    return max(1, min(limit or default, maximum))


def assert_readonly_sql(sql: str) -> None:
    """Exactly one SELECT (FROM, WITH, VALUES, PIVOT, DESCRIBE, SHOW and EXPLAIN SELECT count as one), by DuckDB's parser."""
    import duckdb

    kinds = [statement.type for statement in duckdb.extract_statements(sql)]
    if kinds == [duckdb.StatementType.SELECT]:
        return
    if kinds == [duckdb.StatementType.MULTI]:
        # A PIVOT without IN (...): DuckDB lists the values in a step of its own first. COPY (PIVOT ...) TO
        # and CREATE TABLE ... AS PIVOT are of this type too, but only a query is also a subquery.
        try:
            inner = duckdb.extract_statements("SELECT EXISTS (\n" + sql.strip().rstrip(";") + "\n)")
        except duckdb.ParserException:
            inner = []
        if [statement.type for statement in inner] == [duckdb.StatementType.MULTI]:
            return
    explained = re.match(r"\s*EXPLAIN(?:\s+ANALYZE)?\b", sql, flags=re.IGNORECASE)
    if kinds == [duckdb.StatementType.EXPLAIN] and explained:
        return assert_readonly_sql(sql[explained.end():])
    raise ValueError("Only one SELECT statement is allowed")


def qualify_from_clause(
    sql: str,
    source: str,
    table_name: str = CON_REGISTER_NAME,
    other_tables: Iterable[str] = (),
) -> str:
    """Prefix FROM self unless the SQL already reads a registered table.

    other_tables are extra registered tables or views (for example a recent
    view); SQL that reads one of them must not get FROM self in front.
    """
    names = [table_name, source, *other_tables]
    pattern = r"\bfrom\s+(?:" + "|".join(re.escape(name) for name in names if name) + r")\b"
    if re.search(pattern, sql, flags=re.IGNORECASE):
        return sql
    return f"FROM {table_name} " + sql


def prepare_sql(
    sql: str,
    source: str,
    limit: Optional[int] = None,
    table_name: str = CON_REGISTER_NAME,
    default_limit: int = DEFAULT_SQL_ROW_LIMIT,
    max_limit: int = MAX_SQL_ROW_LIMIT,
    other_tables: Iterable[str] = (),
) -> tuple[str, int]:
    import duckdb

    sql = (sql or "").strip()
    if not sql:
        raise ValueError("sql is required")
    qualified = qualify_from_clause(sql, source, table_name=table_name, other_tables=other_tables)
    # Refuse here what is no SELECT, also when it no longer parses behind FROM self (COPY self TO 'x').
    # A plain syntax error is reported when the SQL runs.
    for text in (qualified, sql):
        try:
            assert_readonly_sql(text)
            break
        except duckdb.ParserException:
            continue
    return qualified, clamp_sql_limit(limit, default=default_limit, maximum=max_limit)


def _sql_literal(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def lock_down_duckdb(con: Any, allowed_paths: Sequence[str] = ()) -> None:
    """After setup and before a caller's SQL: no file, URL or extension beyond allowed_paths.

    Table functions (read_text, read_csv, glob, read_parquet('...')) are not statements, so the
    one-SELECT check does not stop them; with external access off DuckDB refuses them, while
    the views setup made over allowed_paths keep reading. lock_configuration stops SQL from
    turning it back on.
    """
    paths = [str(p) for p in allowed_paths if p]
    if paths:
        con.execute(f"SET allowed_paths = [{', '.join(_sql_literal(p) for p in paths)}]")
    con.execute("SET autoinstall_known_extensions = false")
    con.execute("SET autoload_known_extensions = false")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")


def _connect(large: bool = False) -> Any:
    """A new in-memory database with the thread, memory and disk limits; not locked down yet."""
    import duckdb

    con = duckdb.connect(config={"threads": 1 if large else DUCKDB_THREADS})
    memory = os.environ.get(LARGE_SQL_MEMORY_LIMIT_ENV if large else SQL_MEMORY_LIMIT_ENV)
    if not memory:
        memory = "{}B".format(con.execute(
            "SELECT least(parse_formatted_bytes(?), parse_formatted_bytes(current_setting('memory_limit')) * ?)::BIGINT",
            [DEFAULT_LARGE_SQL_MEMORY_LIMIT, LARGE_SQL_MEMORY_SHARE] if large else [DEFAULT_SQL_MEMORY_LIMIT, SQL_MEMORY_SHARE],
        ).fetchone()[0])
    con.execute(f"SET memory_limit = {_sql_literal(memory)}")
    con.execute(f"SET max_temp_directory_size = {_sql_literal(MAX_SQL_SPILL)}")
    return con


def _time_left(started: float) -> float:
    seconds = float(os.environ.get(SQL_TIMEOUT_ENV) or DEFAULT_SQL_TIMEOUT_S)
    return max(0.0, started + seconds - time.monotonic())


@contextlib.contextmanager
def _time_limit(con: Any, started: float) -> Iterator[None]:
    """Interrupt con SQL_TIMEOUT_S after started. Repeats: an interrupt between two steps is lost."""
    import duckdb

    seconds = float(os.environ.get(SQL_TIMEOUT_ENV) or DEFAULT_SQL_TIMEOUT_S)
    done = threading.Event()

    def watch() -> None:
        if done.wait(_time_left(started)):
            return
        con.interrupt()
        while not done.wait(0.25):
            con.interrupt()

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    except duckdb.InterruptException as exc:
        raise ValueError(
            f"The query was stopped after {seconds:g} seconds; read fewer rows or columns"
        ) from exc
    finally:
        done.set()
        watcher.join()      # before the caller closes con


def _rows(relation: Any, limit: Optional[int]) -> Any:
    """Run it, cut to limit + 1 rows inside DuckDB (one more, so truncate_frame can tell)."""
    return (relation if limit is None else relation.limit(limit + 1)).pl()


def run_duckdb_sql(
    sql: str,
    setup: Callable[[Any], None],
    allowed_paths: Sequence[str] = (),
    limit: Optional[int] = None,
) -> Any:
    """Run caller SQL after setup on a database of its own; it may read only allowed_paths."""
    import duckdb

    assert_readonly_sql(sql)
    started = time.monotonic()
    try:
        return _run_own(_connect(), sql, setup, allowed_paths, limit, started)
    except duckdb.OutOfMemoryException:
        pass
    return _run_large(sql, setup, allowed_paths, limit, started)


def _run_own(con: Any, sql: str, setup: Callable[[Any], None], allowed_paths: Sequence[str],
             limit: Optional[int], started: float) -> Any:
    try:
        with _time_limit(con, started):
            setup(con)
            lock_down_duckdb(con, allowed_paths)
            return _rows(con.sql(sql), limit)
    finally:
        con.close()


_LARGE_LOCK = threading.Lock()


def _run_large(sql: str, setup: Callable[[Any], None], allowed_paths: Sequence[str],
               limit: Optional[int], started: float) -> Any:
    """For a query that ran out of memory or surely would: one thread, a larger limit, one such query at a time.

    Every thread holds its own copy of all the columns it reads, so SELECT * with ORDER BY or a window
    over about 7,000 columns needs several GB a thread. A first try and this one together get SQL_TIMEOUT_S.
    """
    import duckdb

    if not _LARGE_LOCK.acquire(timeout=_time_left(started)):
        raise ValueError("Another large query is still running; try again later, or name the columns you need")
    try:
        return _run_own(_connect(large=True), sql, setup, allowed_paths, limit, started)
    except duckdb.OutOfMemoryException as exc:
        raise ValueError("The query needs too much memory; read fewer rows, or name the columns you need") from exc
    finally:
        _LARGE_LOCK.release()


# --- one kept database per set of files ---------------------------------------------------------------
#
# Opening a board-results parquet (about 7,000 columns) takes 10 to 15 seconds, the query itself a few
# tenths. A kept database reads the header once (DuckDB checks the file time, so a replaced file is
# noticed). Each request gets a connection of its own with temporary views, which other requests cannot
# see, over only the columns its SQL names.
#
# Requests share the kept database, so it takes only SQL that cannot change or show anything but the
# request's own views: plain SELECTs over those views, no table function that opens or lists something,
# no function with a side effect. All other SQL still gets a database of its own (run_duckdb_sql).

_PLAIN_TABLE_FUNCTIONS = {"unnest", "range", "generate_series"}
_PLAIN_NODES = {"SELECT_NODE", "SET_OPERATION_NODE", "RECURSIVE_CTE_NODE", "CTE_NODE"}
_PLAIN_SOURCES = {"BASE_TABLE", "SUBQUERY", "JOIN", "EMPTY", "EXPRESSION_LIST", "TABLE_FUNCTION", "PIVOT", "CTE"}
_HARMLESS_VOLATILE = {"random"}


class _KeptDatabase:
    def __init__(self, allowed_paths: Sequence[str]) -> None:
        self.con = _connect()
        # GLOBAL: a plain SET does not reach the cursors.
        self.con.execute("SET GLOBAL parquet_metadata_cache = true")
        self.side_effects = {
            str(name).lower()
            for (name,) in self.con.execute(
                "SELECT DISTINCT function_name FROM duckdb_functions() "
                "WHERE has_side_effects OR stability = 'VOLATILE'"
            ).fetchall()
        } - _HARMLESS_VOLATILE
        lock_down_duckdb(self.con, allowed_paths)

    def close(self) -> None:
        self.con.close()        # requests still running on a cursor finish; the memory goes with the last


_KEPT: "OrderedDict[tuple, _KeptDatabase]" = OrderedDict()
_KEPT_LOCK = threading.Lock()


def _kept_cursor(allowed_paths: Sequence[str]) -> tuple[_KeptDatabase, Any]:
    """The kept database of these files and a new connection to it (made under the lock, before any close)."""
    key = tuple(str(p) for p in allowed_paths if p)
    with _KEPT_LOCK:
        kept = _KEPT.get(key)
        if kept is None:
            kept = _KEPT[key] = _KeptDatabase(key)
        _KEPT.move_to_end(key)
        con = kept.con.cursor()
        old = [_KEPT.popitem(last=False)[1] for _ in range(len(_KEPT) - MAX_KEPT_DATABASES)]
    for database in old:
        database.close()
    return kept, con


def _forget(kept: _KeptDatabase) -> None:
    with _KEPT_LOCK:
        for key in [k for k, v in _KEPT.items() if v is kept]:
            del _KEPT[key]
    kept.close()


def close_kept_databases() -> None:
    with _KEPT_LOCK:
        old = list(_KEPT.values())
        _KEPT.clear()
    for database in old:
        database.close()


def _tree_nodes(tree: Any) -> Iterator[Dict[str, Any]]:
    stack = [tree]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            yield item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _read_plan(con: Any, sql: str, tables: Iterable[str], side_effects: Iterable[str]) -> tuple[bool, Optional[Set[str]], bool]:
    """(may use the kept database, the words of the SQL in lower case or None when it needs every column,
    whether it sorts, joins or ranks rows and so holds many of them in memory).

    From DuckDB's own parse tree. A column is read if its name appears anywhere in the tree, so the
    words can only be too many. Every column is needed for a star, COLUMNS(...), #1, NATURAL JOIN,
    PIVOT, and a table named as a value (SELECT self FROM self).
    """
    tree = json.loads(con.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    if tree.get("error") or len(tree.get("statements") or []) != 1:
        return False, None, False
    nodes = list(_tree_nodes(tree["statements"]))
    known = {str(name).lower() for name in tables}
    known |= {str(n["key"]).lower() for n in nodes if "key" in n and "value" in n}      # WITH names
    relations: Set[str] = set(known)
    words: Set[str] = set()
    single: Set[str] = set()
    every_column = holds_rows = False
    for node in nodes:
        kind = str(node.get("type") or "")
        cls = str(node.get("class") or "")
        holds_rows |= cls == "WINDOW" or kind in ("JOIN", "ORDER_MODIFIER", "DISTINCT_MODIFIER")
        words.update(v.lower() for v in node.values() if isinstance(v, str))
        for value in node.values():
            if isinstance(value, list):
                words.update(v.lower() for v in value if isinstance(v, str))
        if cls:
            name = str(node.get("function_name") or "").lower()
            if name and (name in side_effects or node.get("schema") or node.get("catalog")):
                return False, None, False
            if cls in ("STAR", "POSITIONAL_REFERENCE"):
                every_column = True
            if cls == "COLUMN_REF" and len(node.get("column_names") or []) == 1:
                single.add(str(node["column_names"][0]).lower())
        elif kind.endswith("_NODE"):
            if kind not in _PLAIN_NODES:
                return False, None, False
        elif "query_location" in node:                                                  # a FROM item
            if kind not in _PLAIN_SOURCES:
                return False, None, False
            relations.add(str(node.get("alias") or "").lower())
            if kind == "BASE_TABLE" and (
                str(node.get("table_name") or "").lower() not in known
                or node.get("schema_name") or node.get("catalog_name")
            ):
                return False, None, False
            if kind == "TABLE_FUNCTION":
                function = str((node.get("function") or {}).get("function_name") or "").lower()
                if function not in _PLAIN_TABLE_FUNCTIONS:
                    return False, None, False
            if kind == "PIVOT" or node.get("ref_type") == "NATURAL":
                every_column = True
    if single & relations:
        every_column = True
    return True, None if every_column else words, holds_rows


_PARQUET_NAMES: Dict[str, tuple] = {}


def parquet_names(path: Any) -> List[str]:
    """Column names of a parquet file, read again only when the file changed."""
    import polars as pl

    path = str(path)
    stat = os.stat(path)
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _PARQUET_NAMES.get(path)
    if cached is None or cached[0] != stamp:
        cached = _PARQUET_NAMES[path] = (stamp, list(pl.read_parquet_schema(path)))
    return cached[1]


def parquet_source(path: Any, words: Optional[Iterable[str]] = None) -> str:
    """FROM item over path: every column (words None), or only the columns named in words, in file order."""
    scan = f"read_parquet({_sql_literal(path)})"
    if words is None:
        return scan
    names = parquet_names(path)
    if len({name.lower() for name in names}) != len(names):
        return scan         # DuckDB renames such columns; let it
    wanted = {word.lower() for word in words}
    named = [name for name in names if name.lower() in wanted] or names[:1]     # COUNT(*) needs one
    listed = ", ".join('"' + name.replace('"', '""') + '"' for name in named)
    return f"(SELECT {listed} FROM {scan})"


def run_kept_duckdb_sql(
    sql: str,
    setup: Callable[..., None],
    allowed_paths: Sequence[str],
    tables: Iterable[str],
    limit: Optional[int] = None,
) -> Any:
    """run_duckdb_sql for parquet files, on the kept database of these files where the SQL allows it.

    setup(con, create, words) makes the views named in tables: create is "CREATE VIEW" or
    "CREATE TEMP VIEW", words goes to parquet_source. The answer is that of run_duckdb_sql.
    """
    import duckdb

    assert_readonly_sql(sql)
    started = time.monotonic()

    def setup_own(own: Any) -> None:
        setup(own, "CREATE VIEW", None)

    kept, con = _kept_cursor(allowed_paths)
    try:
        try:
            plain, words, holds_rows = _read_plan(con, sql, tables, kept.side_effects)
            if plain:
                with _time_limit(con, started):
                    setup(con, "CREATE OR REPLACE TEMP VIEW", words)
                    try:
                        relation = con.sql(sql)         # binds, reads nothing
                    except (duckdb.BinderException, duckdb.CatalogException):
                        if words is None:
                            raise
                        # Again with every column, so that the message can suggest the right name.
                        setup(con, "CREATE OR REPLACE TEMP VIEW", None)
                        relation = con.sql(sql)
                    if not (holds_rows and len(relation.columns) > WIDE_RESULT_COLUMNS):
                        return _rows(relation, limit)
                    relation = None
        finally:
            con.close()
    except (duckdb.FatalException, duckdb.InternalException):
        _forget(kept)       # DuckDB refuses all further work on a database after such an error
        raise
    except duckdb.OutOfMemoryException:
        plain, relation = True, None        # let go of what it had read before the second try
    if plain:
        return _run_large(sql, setup_own, allowed_paths, limit, started)
    return run_duckdb_sql(sql, setup_own, allowed_paths=allowed_paths, limit=limit)


def truncate_frame(result: Any, limit: int) -> tuple[Any, bool]:
    truncated = result.height > limit
    if truncated:
        result = result.head(limit)
    return result, truncated


def flatten_favorites_payload(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    buttons = payload.get("Buttons") or {}
    id_to_buttons: Dict[str, List[str]] = {}
    if isinstance(buttons, dict):
        for button_id, button in buttons.items():
            if not isinstance(button, dict):
                continue
            for ref in button.get("prompts") or []:
                if isinstance(ref, str) and ref.startswith("@") and len(ref) > 1:
                    id_to_buttons.setdefault(ref[1:], []).append(str(button_id))
    select_boxes = payload.get("SelectBoxes") or {}
    vetted = select_boxes.get("Vetted_Prompts") if isinstance(select_boxes, dict) else {}
    if not isinstance(vetted, dict):
        return []
    favorites: List[Dict[str, Any]] = []
    for fav_id, entry in vetted.items():
        if not isinstance(entry, dict):
            continue
        statements: List[Dict[str, str]] = []
        for item in entry.get("prompts") or []:
            if not isinstance(item, dict):
                continue
            sql = str(item.get("sql") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            if not sql or prompt.startswith("/"):
                continue
            statements.append({"prompt": prompt, "sql": sql})
        if not statements:
            continue
        favorites.append(
            {
                "id": str(fav_id),
                "title": str(entry.get("title") or fav_id),
                "help": str(entry.get("help") or ""),
                "source": str(entry.get("source") or "{Board_Source}"),
                "buttons": id_to_buttons.get(str(fav_id), []),
                "statements": statements,
            }
        )
    return favorites


def select_favorites(
    favorites: Sequence[Dict[str, Any]],
    favorite_id: Optional[str] = None,
) -> Dict[str, Any]:
    wanted = str(favorite_id or "").strip()
    selected = list(favorites)
    if wanted:
        selected = [item for item in selected if item["id"] == wanted]
        if not selected:
            raise KeyError(f"Unknown favorite id {wanted!r}")
    return {"count": len(selected), "favorites": selected}


def health_payload(
    info: Optional[Dict[str, Any]] = None,
    *,
    service: str,
    api_version: str,
    build_tag: str,
    info_first: bool = False,
) -> Dict[str, Any]:
    core = {
        "status": "ok",
        "service": service,
        "api_version": api_version,
        "build_tag": build_tag,
    }
    body = dict(info or {})
    if info_first:
        return {**body, **core}
    return {**core, **body}
