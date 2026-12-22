"""Postgres with a read-only role (when TEST_DATABASE_URL is set), the HTTP API, settings and
a small concurrent load test."""

import asyncio
import base64
import json
import os
import statistics
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from data_analyst import api, cli, settings
from data_analyst.checks import fan_out
from data_analyst.database import (
    PostgresDatabase,
    QueryFailed,
    SQLiteDatabase,
    UnsafeSQL,
    check_sql,
    connect,
)
from data_analyst.demo import build_demo, build_demo_postgres
from data_analyst.evaluation import THRESHOLDS, evaluate
from data_analyst.pipeline import Analyst
from teamcore import FixedLLM, MemoryRateLimiter, ScriptedLLM, SQLRateLimiter, Tracer, make_engine

POSTGRES = os.environ.get("TEST_DATABASE_URL", "")
SCHEMA = "analyst_demo"
ROLE, ROLE_PASSWORD = "analyst_ro_test", "ro-test-password"
CASES = Path(__file__).resolve().parents[1] / "evals" / "cases.jsonl"
TOKEN = "analyst-api-token-123456"

REGIONS = "SELECT region, COUNT(*) AS n FROM customers GROUP BY region ORDER BY region"
INFLATED = (
    "SELECT c.region AS region, SUM(o.total) AS revenue FROM orders o"
    " JOIN order_items i ON i.order_id = o.id JOIN customers c ON c.id = o.customer_id"
    " GROUP BY c.region"
)


def mock(case_id: str) -> dict[str, list[Any]]:
    for line in CASES.read_text().splitlines():
        case = json.loads(line)
        if case["id"] == case_id:
            return {k: list(v) for k, v in case["input"]["mock"].items()}
    raise KeyError(case_id)


def reader_url() -> str:
    parts = urlsplit(POSTGRES)
    netloc = f"{ROLE}:{ROLE_PASSWORD}@{parts.hostname}:{parts.port or 5432}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


@pytest.fixture(scope="module")
def postgres() -> Iterator[str]:
    """The demo data in its own schema, readable by a role that can only SELECT."""
    if not POSTGRES:
        pytest.skip("TEST_DATABASE_URL not set")
    with psycopg.connect(POSTGRES, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone()
        if not exists:
            conn.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{ROLE_PASSWORD}'")
    build_demo_postgres(POSTGRES, schema=SCHEMA, reader=ROLE)
    yield reader_url()
    with psycopg.connect(POSTGRES, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")


@pytest.fixture
def pg(postgres: str) -> Iterator[PostgresDatabase]:
    db = PostgresDatabase(postgres, schema=SCHEMA, timeout=2)
    yield db
    db.close()


@pytest.fixture(scope="module")
def demo_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_demo(tmp_path_factory.mktemp("demo") / "demo.db")


# ---------------------------------------------------------------- Postgres


def test_postgres_gives_the_same_answers_as_sqlite(pg: PostgresDatabase, demo_path: Path) -> None:
    sqlite = SQLiteDatabase(demo_path)
    try:
        assert pg.query(REGIONS).rows == sqlite.query(REGIONS).rows
    finally:
        sqlite.close()
    assert set(pg.tables) == {"customers", "orders", "order_items", "products"}
    assert pg.tables["orders"].rows == 2500 and pg.tables["orders"].key == "id"
    assert pg.schema_text().startswith("Dialect: postgres") and pg.ping()


async def test_eval_set_passes_on_postgres(postgres: str) -> None:
    report = await evaluate(open_db=lambda: PostgresDatabase(postgres, schema=SCHEMA))
    assert report.failures(THRESHOLDS) == [], report.render()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT query_to_xml('select 1', true, true, '')",
        "SELECT set_config('default_transaction_read_only', 'off', false)",
        "SELECT current_setting('data_directory')",
        "SELECT nextval('orders_id_seq')",
        "SELECT * INTO copy_of_orders FROM orders",
        "SELECT * FROM orders FOR UPDATE",
        "SELECT * FROM pg_catalog.pg_user",
        "SELECT * FROM pg_user",
        "SELECT * FROM orders; SELECT 1",
        "COPY orders TO '/tmp/x'",
        "SELECT lo_import('/etc/passwd')",
        "SELECT * FROM ts_stat('select 1')",
        "SELECT table_to_xml_and_xmlschema('other.secrets', true, false, '')",
        "SELECT schema_to_xml_and_xmlschema('other', true, false, '')",
        "SELECT ts_rewrite('a'::tsquery, 'SELECT v, v FROM other.secrets')",
        "WITH pg_settings AS (SELECT * FROM pg_settings) SELECT * FROM pg_settings",
    ],
)
def test_postgres_parser_refuses(sql: str) -> None:
    tables = {"orders", "customers"}
    with pytest.raises(UnsafeSQL):
        check_sql(sql, tables, 100, "postgres")


def test_postgres_session_refuses_writes_even_without_the_parser(pg: PostgresDatabase) -> None:
    with pytest.raises(QueryFailed):
        pg._run("INSERT INTO customers VALUES (9999, 'North', '2026-01-01', 'guest')")
    with pytest.raises(QueryFailed):
        pg._run("SET default_transaction_read_only = off; DELETE FROM orders")
    with pytest.raises(QueryFailed, match="does not exist"):
        pg.query("SELECT nope FROM orders")
    assert pg.query("SELECT COUNT(*) AS n FROM orders").rows == [{"n": 2500}]


def test_postgres_statement_timeout(postgres: str) -> None:
    db = PostgresDatabase(postgres, schema=SCHEMA, timeout=0.3)
    try:
        with pytest.raises(UnsafeSQL, match="longer than"):
            db._run("SELECT count(*) FROM generate_series(1, 100000000)")
        assert db.ping()  # the session is still usable afterwards
    finally:
        db.close()


def test_a_role_that_can_write_is_refused() -> None:
    if not POSTGRES:
        pytest.skip("TEST_DATABASE_URL not set")
    build_demo_postgres(POSTGRES, schema="analyst_owner")
    try:
        with pytest.raises(PermissionError, match="read-only role"):
            PostgresDatabase(POSTGRES, schema="analyst_owner")
        db = connect(POSTGRES, schema="analyst_owner", allow_writable_role=True)
        assert db.query("SELECT COUNT(*) AS n FROM customers").rows == [{"n": 400}]
        db.close()
    finally:
        with psycopg.connect(POSTGRES, autocommit=True) as conn:
            conn.execute("DROP SCHEMA analyst_owner CASCADE")
    with pytest.raises(ValueError):
        PostgresDatabase(POSTGRES, schema="bad; drop")
    with pytest.raises(ValueError):
        build_demo_postgres(POSTGRES, schema="bad name")


@pytest.mark.parametrize("settings", [("off", "2s"), ("on", "0")])
def test_a_session_without_its_startup_options_is_refused(
    postgres: str, monkeypatch: pytest.MonkeyPatch, settings: tuple[str, str]
) -> None:
    """What a pooler that drops the options startup parameter would leave behind."""
    monkeypatch.setattr(PostgresDatabase, "_execute", lambda self, sql, params=(): [settings])
    with pytest.raises(PermissionError, match="did not start read-only"):
        PostgresDatabase(postgres, schema=SCHEMA)


def test_postgres_numeric_values_are_plain_numbers(pg: PostgresDatabase) -> None:
    """AVG of integers and ROUND are NUMERIC in Postgres; the analysis needs numbers."""
    from data_analyst.stats import Describe, run_step

    result = pg.query(
        "SELECT channel, AVG(id) AS ids, ROUND(AVG(total)::numeric, 2) AS average"
        " FROM orders GROUP BY channel ORDER BY channel"
    )
    assert all(isinstance(row["average"], float) for row in result.rows)
    assert all(isinstance(row["ids"], float) for row in result.rows)
    described = run_step(result.rows, Describe(op="describe", column="average"))
    assert described["n"] == len(result.rows)


def test_postgres_reconnects_after_the_server_drops_connections(pg: PostgresDatabase) -> None:
    assert pg.query("SELECT COUNT(*) AS n FROM orders").rows == [{"n": 2500}]
    with psycopg.connect(POSTGRES, autocommit=True) as admin:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (ROLE,)
        )
    assert pg.query("SELECT COUNT(*) AS n FROM orders").rows == [{"n": 2500}]
    assert pg.ping()


def test_postgres_queries_run_in_parallel(pg: PostgresDatabase) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    started = time.perf_counter()
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda _: pg._run("SELECT pg_sleep(0.4)"), range(3)))
    assert time.perf_counter() - started < 1.0  # three at once, not one after another


def test_fan_out_check_on_postgres(pg: PostgresDatabase) -> None:
    issue = fan_out(pg, INFLATED)
    assert issue is not None and "inflated" in issue


# ---------------------------------------------------------------- API


@pytest.fixture
def sqlite_db(demo_path: Path) -> Iterator[SQLiteDatabase]:
    db = SQLiteDatabase(demo_path)
    yield db
    db.close()


def client(db: SQLiteDatabase, llm: Any, **options: Any) -> TestClient:
    analyst = Analyst(llm, db, tracer=Tracer(otel=False))
    app = api.create_app(analyst, db, TOKEN, MemoryRateLimiter(100, 60), **options)
    return TestClient(app)


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_ask_returns_sql_findings_and_a_chart(sqlite_db: SQLiteDatabase) -> None:
    http = client(sqlite_db, ScriptedLLM(mock("answered-first-pass")))
    assert http.post("/ask", json={"question": "Revenue by region?"}).status_code == 401
    response = http.post("/ask", headers=AUTH, json={"question": "Which region earns most?"})
    assert response.status_code == 200
    answer = response.json()
    assert answer["status"] == "answered" and "SUM(o.total)" in answer["sql"]
    assert answer["chart"]["mark"] and len(answer["preview"]) == 4
    assert http.post("/ask", headers=AUTH, json={"question": "x"}).status_code == 422
    schema = http.get("/schema", headers=AUTH).json()
    assert schema["dialect"] == "sqlite" and {t["name"] for t in schema["tables"]} >= {"orders"}
    assert http.get("/readyz").json()["ready"] is True


def test_busy_server_says_so(sqlite_db: SQLiteDatabase) -> None:
    slow = FixedLLM({k: v[0] for k, v in mock("answered-first-pass").items()}, delay=0.3)
    analyst = Analyst(slow, sqlite_db, tracer=Tracer(otel=False))
    app = api.create_app(
        analyst, sqlite_db, None, MemoryRateLimiter(100, 60), max_concurrent=1, queue_timeout=0.05
    )

    async def two() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://a") as http:
            replies = await asyncio.gather(
                *(http.post("/ask", json={"question": "Revenue by region?"}) for _ in range(2))
            )
        return sorted(r.status_code for r in replies)

    assert asyncio.run(two()) == [200, 503]


def test_app_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, demo_path: Path) -> None:
    monkeypatch.setenv("ANALYST_DB", str(demo_path))
    monkeypatch.delenv("ANALYST_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ANALYST_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.delenv("ANALYST_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="ANALYST_API_TOKEN"):
        api.app_from_env()
    monkeypatch.setenv("ANALYST_API_TOKEN", TOKEN)
    with TestClient(api.app_from_env()) as http:
        assert http.get("/schema", headers=AUTH).json()["dialect"] == "sqlite"


def test_settings(tmp_path: Path, demo_path: Path) -> None:
    db = settings.open_database({"ANALYST_DB": str(demo_path), "ANALYST_MAX_ROWS": "7"})
    assert isinstance(db, SQLiteDatabase) and db.max_rows == 7
    db.close()
    assert settings.state_database({"DATABASE_URL": "postgresql://s/t"}) == "postgresql://s/t"
    path = settings.state_database({"ANALYST_STATE_DB": str(tmp_path / "s" / "state.db")})
    assert path.endswith("state.db") and (tmp_path / "s").is_dir()
    if POSTGRES:
        with pytest.raises(PermissionError):
            settings.open_database({"ANALYST_DATABASE_URL": POSTGRES, "ANALYST_SCHEMA": "public"})


def test_cli_serve_and_postgres_demo(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    import uvicorn

    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    assert cli.main(["serve", "--workers", "2"]) == 0
    assert seen["app"] == "data_analyst.api:app_from_env" and seen["workers"] == 2
    monkeypatch.setattr(cli, "build_demo_postgres", lambda url, **kw: seen.update(kw) or "s in db")
    assert cli.main(["demo-db", "--postgres", "postgresql://o@h/d", "--grant-to", "ro"]) == 0
    assert seen["reader"] == "ro" and "wrote s in db" in capsys.readouterr().out


# ---------------------------------------------------------------- load


async def test_concurrent_questions(sqlite_db: SQLiteDatabase, tmp_path: Path) -> None:
    """Catches blocking calls on the event loop, lock contention around the shared connection and
    a rate limiter that throttles below its limit. Generous bounds for a shared CI runner;
    ``load/locustfile.py`` is for real load runs."""
    replies = {k: v[0] for k, v in mock("answered-first-pass").items()}
    analyst = Analyst(FixedLLM(replies, delay=0.01), sqlite_db, tracer=Tracer(otel=False))
    limiter = SQLRateLimiter(make_engine(str(tmp_path / "state.db")), limit=10_000)
    app = api.create_app(analyst, sqlite_db, TOKEN, limiter, max_concurrent=16)
    latencies: list[float] = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://analyst") as http:
        gate = asyncio.Semaphore(16)

        async def one() -> int:
            async with gate:
                started = time.perf_counter()
                response = await http.post(
                    "/ask", headers=AUTH, json={"question": "Which region earns most?"}
                )
                latencies.append(time.perf_counter() - started)
                return response.status_code

        statuses = await asyncio.gather(*(one() for _ in range(120)))
    assert set(statuses) == {200}
    p95 = statistics.quantiles(latencies, n=20)[-1]
    assert p95 < 3.0, f"p95 {p95:.3f}s"


def test_basic_auth_is_not_accepted(sqlite_db: SQLiteDatabase) -> None:
    http = client(sqlite_db, ScriptedLLM({}))
    basic = {"Authorization": "Basic " + base64.b64encode(f"x:{TOKEN}".encode()).decode()}
    assert http.get("/schema", headers=basic).status_code == 401
