"""Read-only access to the database, enforced three times over, on SQLite or Postgres.

1. ``check_sql`` parses the query with sqlglot: one statement, SELECT only (no ``SELECT INTO``,
   no row locks), known tables only, no dangerous functions, and a row limit is added or lowered.
2. The session is read-only: SQLite opens the file with ``mode=ro`` and ``PRAGMA query_only``;
   Postgres sessions start with ``default_transaction_read_only`` and a ``statement_timeout``.
   Postgres connections come from a small pool, checked before use and replaced when the server
   drops them, so a database restart heals itself and questions don't queue on one connection.
   ``NUMERIC`` values (``SUM`` of integers, ``AVG``, ``ROUND``, money columns) come back as
   floats, like every other number.
3. Below the session, the database itself refuses writes: a SQLite authorizer allows reads only,
   and on Postgres the connecting role must hold no write privilege on any table (checked when
   connecting; see ``PostgresDatabase``). So even a query that slipped past the parser could not
   write, read files or load an extension.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel

DENIED_FUNCTIONS = frozenset({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"})
# Postgres functions that read files, run SQL from a string (which would bypass the table check),
# change settings, write sequences or reach other servers.
POSTGRES_DENIED = frozenset(
    {
        "set_config",
        "current_setting",
        "nextval",
        "setval",
        "ts_stat",
        "ts_rewrite",
        "dblink",
        "dblink_exec",
        "copy",
    }
)
# Every *_to_xml* function reads a table, schema or query named in a string.
_POSTGRES_DENIED_PATTERN = re.compile(r"^(pg_|lo_|dblink|txid_)|_to_xml")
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
    exp.Into,
    exp.Lock,
    exp.Copy,
)


class UnsafeSQL(Exception):
    """The query is not a single read-only SELECT over allowed tables."""


class QueryFailed(Exception):
    """The database rejected or failed a query that passed the checks (a typo, a type error)."""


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

    implicit_key: str | None = "rowid"

    @property
    def key(self) -> str | None:
        """A column that identifies a row, for the fan-out check; None when there isn't one."""
        keys = [c.name for c in self.columns if c.primary_key]
        return keys[0] if len(keys) == 1 else self.implicit_key


def _denied(name: str, dialect: str) -> bool:
    if name in DENIED_FUNCTIONS:
        return True
    return dialect == "postgres" and (
        name in POSTGRES_DENIED or bool(_POSTGRES_DENIED_PATTERN.search(name))
    )


def check_sql(sql: str, tables: set[str], max_rows: int, dialect: str = "sqlite") -> str:
    """Return a safe, limited version of ``sql`` or raise UnsafeSQL."""
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as exc:
        # TokenError: an unterminated string, identifier or comment. Either way the model gets
        # the message back and another try, rather than the question failing.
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
            names = {node.key.lower(), (node.name or "").lower()}
            if isinstance(node, exp.Anonymous):
                names = {(node.name or "").lower()}
            for name in names:
                if name and _denied(name, dialect):
                    raise UnsafeSQL(f"function {name} is not allowed")
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        if table.args.get("db") or table.args.get("catalog"):
            raise UnsafeSQL(f"schema-qualified table {table.sql()} is not allowed")
        if name not in tables and not _names_a_cte(table, dialect):
            raise UnsafeSQL(f"unknown table {table.name}")
    limit = tree.args.get("limit")
    current = None
    if isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal):
        current = int(limit.expression.name) if limit.expression.is_int else None
    if current is None or current > max_rows:
        tree = tree.limit(max_rows, copy=False) if current is None else _set_limit(tree, max_rows)
    try:
        # Raise rather than silently drop syntax the generator cannot express (CTE column lists).
        return tree.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    except sqlglot.errors.UnsupportedError as exc:
        raise UnsafeSQL(f"rewrite the query without this syntax: {exc}") from exc


def _names_a_cte(table: exp.Table, dialect: str) -> bool:
    """Whether ``table`` refers to a CTE in scope where it appears, as the database resolves it.

    A CTE is visible in its own query's body and to the CTEs after it; in a recursive WITH (any
    WITH on SQLite) to every CTE in the list, itself included. Anywhere else the name is a real
    table, which may be a catalog view: ``WITH pg_roles AS (SELECT * FROM pg_roles)`` reads
    ``pg_catalog.pg_roles``.
    """
    name = table.name.lower()
    node: exp.Expression = table
    while (parent := node.parent) is not None:
        if isinstance(parent, exp.With):
            ctes = parent.expressions
            if parent.args.get("recursive") or dialect == "sqlite":
                visible = ctes
            else:
                visible = ctes[: next((i for i, cte in enumerate(ctes) if cte is node), 0)]
        else:
            with_ = parent.args.get("with")
            visible = with_.expressions if isinstance(with_, exp.With) and with_ is not node else []
        if any(cte.alias_or_name.lower() == name for cte in visible):
            return True
        node = parent
    return False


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


class Database(ABC):
    """A read-only database the analyst may query. Use :func:`connect` to open one."""

    dialect: str = "sqlite"
    max_rows: int
    timeout: float
    tables: dict[str, Table]

    @abstractmethod
    def _run(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        """Execute already-checked SQL; raise UnsafeSQL on timeout, QueryFailed on errors."""

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def ping(self) -> bool: ...

    def schema_text(self) -> str:
        lines = []
        for table in self.tables.values():
            cols = ", ".join(
                f"{c.name} {c.type}{' PRIMARY KEY' if c.primary_key else ''}" for c in table.columns
            )
            lines.append(f"{table.name} ({table.rows} rows): {cols}")
        return f"Dialect: {self.dialect}\n" + "\n".join(lines)

    def query(self, sql: str) -> QueryResult:
        safe = check_sql(sql, set(self.tables), self.max_rows, self.dialect)
        started = time.perf_counter()
        columns, rows = self._run(safe)
        if duplicates := sorted({c for c in columns if columns.count(c) > 1}):
            # Rows are dicts by column name: a repeated name would silently drop a column.
            raise QueryFailed(f"duplicate column names {duplicates}; give each column an alias")
        return QueryResult(
            columns,
            [dict(zip(columns, (_cell(v) for v in row), strict=True)) for row in rows],
            safe,
            len(rows) >= self.max_rows,
            time.perf_counter() - started,
        )

    def count(self, sql: str) -> tuple[int, int]:
        """Run a two-number COUNT query built by the critic (checked like any other)."""
        _, rows = self._run(check_sql(sql, set(self.tables), 1, self.dialect))
        return int(rows[0][0]), int(rows[0][1])


class SQLiteDatabase(Database):
    dialect = "sqlite"

    def __init__(self, path: str | Path, *, max_rows: int = 5000, timeout: float = 10.0) -> None:
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(self.path)
        self.max_rows = max_rows
        self.timeout = timeout
        self._lock = threading.Lock()
        # as_uri() percent-encodes the path: a raw "#" or "?" in it would cut off "mode=ro".
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self._conn.execute("PRAGMA query_only = ON")
        self.tables = self._introspect()
        self._conn.set_authorizer(_authorizer)

    def close(self) -> None:
        self._conn.close()

    def ping(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            return False
        return True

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

    def _run(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        deadline = time.monotonic() + self.timeout
        with self._lock:
            self._conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
            try:
                cursor = self._conn.execute(sql)
                rows = cursor.fetchall()
            except sqlite3.DatabaseError as exc:
                if time.monotonic() > deadline:
                    raise UnsafeSQL(f"query ran longer than {self.timeout}s") from exc
                raise QueryFailed(str(exc)) from exc
            finally:
                self._conn.set_progress_handler(None, 0)
        return [d[0] for d in cursor.description or []], rows


class PostgresDatabase(Database):
    """A Postgres schema, read through a role that can only read.

    Every session is opened with ``default_transaction_read_only=on``, a ``statement_timeout``
    and ``search_path`` set to ``schema``. On connect the role's privileges are checked: if it can
    insert, update, delete or truncate any table in the schema, connecting fails unless
    ``allow_writable_role`` is set. Create a dedicated role, for example::

        CREATE ROLE analyst_ro LOGIN PASSWORD '...';
        GRANT USAGE ON SCHEMA public TO analyst_ro;
        GRANT SELECT ON ALL TABLES IN SCHEMA public TO analyst_ro;
    """

    dialect = "postgres"

    def __init__(
        self,
        url: str,
        *,
        schema: str = "public",
        max_rows: int = 5000,
        timeout: float = 10.0,
        allow_writable_role: bool = False,
        pool_size: int = 4,
    ) -> None:
        import psycopg
        from psycopg_pool import ConnectionPool, PoolTimeout

        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
            raise ValueError(f"invalid schema name {schema!r}")
        self.schema, self.max_rows, self.timeout = schema, max_rows, timeout
        self._psycopg = psycopg
        self._unavailable = (psycopg.OperationalError, PoolTimeout)
        options = (
            f"-c default_transaction_read_only=on -c statement_timeout={int(timeout * 1000)}"
            f" -c search_path={schema} -c idle_in_transaction_session_timeout=60000"
        )
        url = url.replace("postgresql+psycopg://", "postgresql://", 1)
        self._pool = ConnectionPool(
            url,
            min_size=1,
            max_size=max(1, pool_size),
            kwargs={"options": options, "autocommit": True, "connect_timeout": 10},
            check=ConnectionPool.check_connection,  # replace connections the server dropped
            timeout=max(timeout, 5.0),
            name="analyst",
            open=True,
        )
        try:
            # A pooler can drop startup options (PgBouncer with ignore_startup_parameters), which
            # would silently leave sessions writable and queries unbounded.
            [(read_only, statement_timeout)] = self._execute(
                "SELECT current_setting('transaction_read_only'),"
                " current_setting('statement_timeout')"
            )
            if read_only != "on" or statement_timeout in ("0", ""):
                raise PermissionError(
                    "the session did not start read-only with a statement timeout; connect to"
                    " Postgres directly or let the pooler pass the options startup parameter"
                )
            writable = self.writable_tables()
            if writable and not allow_writable_role:
                raise PermissionError(
                    "the database role can write to "
                    + ", ".join(writable[:5])
                    + "; connect with a read-only role (see PostgresDatabase)"
                )
            self.tables = self._introspect()
        except BaseException:
            self._pool.close()
            raise

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self._pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def close(self) -> None:
        self._pool.close()

    def ping(self) -> bool:
        try:
            self._execute("SELECT 1")
        except (self._psycopg.Error, *self._unavailable):
            return False
        return True

    def writable_tables(self) -> list[str]:
        rows = self._execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s"
            " AND has_table_privilege(quote_ident(table_schema) || '.' || quote_ident(table_name),"
            " 'INSERT, UPDATE, DELETE, TRUNCATE') ORDER BY table_name",
            (self.schema,),
        )
        return [r[0] for r in rows]

    def _introspect(self) -> dict[str, Table]:
        # information_schema hides constraints from roles that can only SELECT, so primary keys
        # come from pg_index.
        rows = self._execute(
            """
            SELECT c.table_name, c.column_name, c.data_type,
                   COALESCE((
                       SELECT bool_or(i.indisprimary) FROM pg_index i
                       JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                       WHERE i.indrelid = to_regclass(
                               quote_ident(c.table_schema) || '.' || quote_ident(c.table_name))
                         AND a.attname = c.column_name
                   ), false) AS pk
            FROM information_schema.columns c
            JOIN information_schema.tables tb
              ON tb.table_schema = c.table_schema AND tb.table_name = c.table_name
            WHERE c.table_schema = %s AND tb.table_type = 'BASE TABLE'
              AND has_table_privilege(
                    quote_ident(c.table_schema) || '.' || quote_ident(c.table_name), 'SELECT')
            ORDER BY c.table_name, c.ordinal_position
            """,
            (self.schema,),
        )
        columns: dict[str, list[Column]] = {}
        for table, column, data_type, pk in rows:
            columns.setdefault(table, []).append(Column(column, data_type, bool(pk)))
        tables = {}
        for name, cols in columns.items():
            found = self._execute(
                "SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(%s)",
                (f'"{self.schema}"."{name}"',),
            )
            count = found[0][0] if found else None
            if count is None or count < 0:  # never analysed: count it
                quoted = '"' + name.replace('"', '""') + '"'
                exact = self._execute(f"SELECT count(*) FROM {quoted}")  # noqa: S608
                count = exact[0][0] if exact else 0
            tables[name.lower()] = Table(name, cols, int(count), implicit_key=None)
        return tables

    def _run(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        errors = self._psycopg.errors
        try:
            with self._pool.connection() as conn:
                cursor = conn.execute(sql)
                rows = cursor.fetchall()
                columns = [d.name for d in cursor.description or []]
        except errors.QueryCanceled as exc:
            raise UnsafeSQL(f"query ran longer than {self.timeout}s") from exc
        except self._unavailable as exc:
            raise QueryFailed(f"the database is unavailable: {exc}") from exc
        except self._psycopg.Error as exc:
            raise QueryFailed(str(exc).strip()) from exc
        return columns, [tuple(_plain(v) for v in row) for row in rows]


def _cell(value: Any) -> Any:
    """Binary values (BLOB, bytea) as a short placeholder: raw bytes can't go into the JSON
    answer, the prompts or a chart, and are no use to the analysis steps."""
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(value)} bytes>"
    return value


def _plain(value: Any) -> Any:
    """NUMERIC arrives as Decimal; the analysis steps and JSON want plain numbers."""
    return float(value) if isinstance(value, Decimal) else value


def connect(target: str | Path, **options: Any) -> Database:
    """A Postgres URL (``postgresql://...``) or the path of a SQLite file."""
    text = str(target)
    if text.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
        return PostgresDatabase(text.replace("postgres://", "postgresql://", 1), **options)
    return SQLiteDatabase(text, **options)
