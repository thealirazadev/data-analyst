"""Read-only access to the database, enforced three times over.

1. ``check_sql`` parses the query with sqlglot: one statement, SELECT only, known tables only,
   no dangerous functions, and a row limit is added or lowered.
2. The connection is opened read-only (``mode=ro``) with ``PRAGMA query_only``.
3. A SQLite authorizer refuses anything but reads, so even a query that slipped past the parser
   could not write, attach a file or load an extension. A progress handler enforces a timeout.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel

DENIED_FUNCTIONS = frozenset({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"})
WRITE_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,
    exp.Merge,
    exp.TruncateTable,
    exp.Pragma,
    exp.Attach,
    exp.Detach,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Set,
)


class UnsafeSQL(Exception):
    """The query is not a single read-only SELECT over allowed tables."""


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    primary_key: bool


@dataclass(frozen=True)
class Table:
    name: str
    columns: list[Column]
    rows: int

    @property
    def key(self) -> str:
        keys = [c.name for c in self.columns if c.primary_key]
        return keys[0] if len(keys) == 1 else "rowid"


def check_sql(sql: str, tables: set[str], max_rows: int) -> str:
    """Return a safe, limited version of ``sql`` or raise UnsafeSQL."""
    try:
        statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
    except sqlglot.errors.ParseError as exc:
        raise UnsafeSQL(f"could not parse SQL: {exc}") from exc
    if len(statements) != 1:
        raise UnsafeSQL("exactly one statement is allowed")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise UnsafeSQL(f"only SELECT queries are allowed, got {tree.key.upper()}")
    for node in tree.walk():
        if isinstance(node, WRITE_NODES):
            raise UnsafeSQL(f"{node.key.upper()} is not allowed")
        if isinstance(node, exp.Func):
            name = (node.name if isinstance(node, exp.Anonymous) else node.key).lower()
            if name in DENIED_FUNCTIONS:
                raise UnsafeSQL(f"function {name} is not allowed")
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        if table.args.get("db") or table.args.get("catalog"):
            raise UnsafeSQL(f"schema-qualified table {table.sql()} is not allowed")
        if name not in tables and name not in ctes:
            raise UnsafeSQL(f"unknown table {table.name}")
    limit = tree.args.get("limit")
    current = None
    if isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal):
        current = int(limit.expression.name) if limit.expression.is_int else None
    if current is None or current > max_rows:
        tree = tree.limit(max_rows, copy=False) if current is None else _set_limit(tree, max_rows)
    try:
        # Raise rather than silently drop syntax the generator cannot express (CTE column lists).
        return tree.sql(dialect="sqlite", unsupported_level=ErrorLevel.RAISE)
    except sqlglot.errors.UnsupportedError as exc:
        raise UnsafeSQL(f"rewrite the query without this syntax: {exc}") from exc


def _set_limit(tree: exp.Query, value: int) -> exp.Query:
    tree.set("limit", exp.Limit(expression=exp.Literal.number(value)))
    return tree


# SQLITE_RECURSIVE (33) is the action code for a recursive CTE, which only reads.
_READ_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, 33}


def _authorizer(
    action: int, arg1: str | None, arg2: str | None, db: str | None, src: str | None
) -> int:
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in DENIED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    sql: str
    truncated: bool
    seconds: float


class Database:
    def __init__(self, path: str | Path, *, max_rows: int = 5000, timeout: float = 10.0) -> None:
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(self.path)
        self.max_rows = max_rows
        self.timeout = timeout
        self._conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        self._conn.execute("PRAGMA query_only = ON")
        self.tables = self._introspect()
        self._conn.set_authorizer(_authorizer)

    def close(self) -> None:
        self._conn.close()

    def _introspect(self) -> dict[str, Table]:
        names = [
            r[0]
            for r in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                " ORDER BY name"
            )
        ]
        tables = {}
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            columns = [
                Column(row[1], row[2] or "", bool(row[5]))
                for row in self._conn.execute(f"PRAGMA table_info({quoted})")
            ]
            (count,) = self._conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()  # noqa: S608
            tables[name.lower()] = Table(name, columns, int(count))
        return tables

    def schema_text(self) -> str:
        lines = []
        for table in self.tables.values():
            cols = ", ".join(
                f"{c.name} {c.type}{' PRIMARY KEY' if c.primary_key else ''}" for c in table.columns
            )
            lines.append(f"{table.name} ({table.rows} rows): {cols}")
        return "\n".join(lines)

    def query(self, sql: str) -> QueryResult:
        safe = check_sql(sql, set(self.tables), self.max_rows)
        deadline = time.monotonic() + self.timeout
        self._conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        started = time.perf_counter()
        try:
            cursor = self._conn.execute(safe)
            rows = cursor.fetchall()
        except sqlite3.DatabaseError as exc:
            if time.monotonic() > deadline:
                raise UnsafeSQL(f"query ran longer than {self.timeout}s") from exc
            raise
        finally:
            self._conn.set_progress_handler(None, 0)
        columns = [d[0] for d in cursor.description or []]
        return QueryResult(
            columns,
            [dict(zip(columns, row, strict=True)) for row in rows],
            safe,
            len(rows) >= self.max_rows,
            time.perf_counter() - started,
        )

    def count(self, sql: str) -> tuple[int, int]:
        """Run a two-number COUNT query built by the critic (already safe by construction)."""
        row = self._conn.execute(check_sql(sql, set(self.tables), 1)).fetchone()
        return int(row[0]), int(row[1])
