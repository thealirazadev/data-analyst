import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from data_analyst import cli
from data_analyst.charts import ChartSpec, chart_problems, html_page, vega_lite
from data_analyst.checks import fan_out, small_groups, truncated, unsupported_numbers
from data_analyst.database import Database, QueryFailed, SQLiteDatabase, UnsafeSQL, check_sql
from data_analyst.demo import build_demo
from data_analyst.evaluation import THRESHOLDS, evaluate
from data_analyst.pipeline import Analyst, Answer
from data_analyst.stats import (
    CompareMeans,
    Correlation,
    Describe,
    GroupAggregate,
    StepError,
    run_step,
    t_two_sided_p,
)
from teamcore import LLMError, ScriptedLLM

CASES = [
    json.loads(line)
    for line in (Path(__file__).resolve().parents[1] / "evals" / "cases.jsonl")
    .read_text()
    .splitlines()
]


@pytest.fixture(scope="module")
def demo_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_demo(tmp_path_factory.mktemp("db") / "demo.db")


@pytest.fixture
def db(demo_path: Path) -> Iterator[Database]:
    database = SQLiteDatabase(demo_path)
    yield database
    database.close()


TABLES = {"orders", "customers"}


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM orders",
        "UPDATE orders SET total = 0",
        "INSERT INTO orders VALUES (1)",
        "DROP TABLE orders",
        "CREATE TABLE x (a)",
        "PRAGMA table_info(orders)",
        "ATTACH 'x.db' AS x",
        "VACUUM",
        "BEGIN",
        "SELECT load_extension('x')",
        "SELECT writefile('a', 'b')",
        "SELECT * FROM orders; DROP TABLE orders",
        "SELECT * FROM secrets",
        "SELECT * FROM main.orders",
        "SELECT * FROM sqlite_master",
        "SELEC nonsense FROM",
        "SELECT 'unterminated FROM orders",
        'SELECT "unterminated FROM orders',
        "SELECT * FROM orders /* unterminated",
    ],
)
def test_guard_refuses(sql: str) -> None:
    with pytest.raises(UnsafeSQL):
        check_sql(sql, TABLES, 100)


def test_binary_values_become_placeholders(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "files.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, data BLOB)")
        conn.execute("INSERT INTO files VALUES (1, ?)", (bytes([0xFF, 0xFE, 0, 0x80]),))
    conn.close()
    db = SQLiteDatabase(path)
    try:
        rows = db.query("SELECT id, data FROM files").rows
    finally:
        db.close()
    assert rows == [{"id": 1, "data": "<4 bytes>"}]
    Answer(question="q", status="answered", preview=rows).model_dump_json()  # serialisable


def test_guard_limits() -> None:
    assert check_sql("SELECT id FROM orders", TABLES, 50).endswith("LIMIT 50")
    assert check_sql("SELECT id FROM orders LIMIT 10", TABLES, 50).endswith("LIMIT 10")
    assert check_sql("SELECT id FROM orders LIMIT 900", TABLES, 50).endswith("LIMIT 50")
    assert "WITH t AS" in check_sql("WITH t AS (SELECT * FROM orders) SELECT * FROM t", TABLES, 5)


@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
def test_a_cte_only_shadows_a_table_where_it_is_in_scope(dialect: str) -> None:
    allowed = [
        "WITH t AS (SELECT * FROM orders), u AS (SELECT * FROM t) SELECT * FROM u",
        "WITH orders AS (SELECT * FROM orders) SELECT * FROM orders",
        "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 3)"
        " SELECT * FROM n",
        "WITH RECURSIVE t AS (SELECT * FROM u), u AS (SELECT * FROM orders) SELECT * FROM t",
        "SELECT * FROM (WITH t AS (SELECT * FROM orders) SELECT * FROM t) AS x",
    ]
    for sql in allowed:
        check_sql(sql, TABLES, 10, dialect)
    # An outer query never sees a CTE by that name; without RECURSIVE, Postgres doesn't let a
    # CTE's own body or the CTEs before it see it either (SQLite does).
    refused = [
        "SELECT * FROM (WITH secrets AS (SELECT 1 AS a) SELECT * FROM secrets) AS x, secrets"
    ]
    if dialect == "postgres":
        refused += [
            "WITH pg_roles AS (SELECT * FROM pg_roles) SELECT * FROM pg_roles",
            "WITH t AS (SELECT * FROM u), u AS (SELECT * FROM orders) SELECT * FROM t",
        ]
    for sql in refused:
        with pytest.raises(UnsafeSQL, match="unknown table"):
            check_sql(sql, TABLES, 10, dialect)


def test_a_path_with_uri_characters_still_opens_that_file_read_only(tmp_path: Path) -> None:
    path = build_demo(tmp_path / "sales #1?.db")
    db = SQLiteDatabase(path)
    try:
        assert "orders" in db.tables
        with pytest.raises(sqlite3.DatabaseError):
            db._conn.execute("CREATE TABLE x (a)")
    finally:
        db.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sales #1?.db"]


def test_repeated_column_names_are_refused_not_collapsed(db: Database) -> None:
    with pytest.raises(QueryFailed, match="duplicate column names"):
        db.query("SELECT o.id, c.id FROM orders o JOIN customers c ON c.id = o.customer_id")
    assert db.query(
        "SELECT o.id, c.id AS customer FROM orders o JOIN customers c ON c.id = o.customer_id"
    ).columns == ["id", "customer"]


def test_connection_is_read_only_even_without_the_parser(db: Database) -> None:
    with pytest.raises(sqlite3.DatabaseError):
        db._conn.execute("DELETE FROM orders")
    with pytest.raises(sqlite3.DatabaseError):
        db._conn.execute("ATTACH DATABASE ':memory:' AS other")
    with pytest.raises(sqlite3.DatabaseError):
        db._conn.execute("SELECT load_extension('x')")


def test_query_and_schema(db: Database) -> None:
    result = db.query("SELECT region, COUNT(*) AS n FROM customers GROUP BY region")
    assert result.columns == ["region", "n"] and sum(r["n"] for r in result.rows) == 400
    assert not result.truncated
    assert "orders (2500 rows)" in db.schema_text() and db.tables["orders"].key == "id"


def test_truncation_and_timeout(demo_path: Path) -> None:
    small = SQLiteDatabase(demo_path, max_rows=10)
    assert small.query("SELECT * FROM orders").truncated
    small.close()
    slow = SQLiteDatabase(demo_path, timeout=0.05)
    try:
        with pytest.raises(UnsafeSQL, match="longer than"):
            slow.query(
                "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n"
                " WHERE i < 100000000) SELECT COUNT(*) FROM n"
            )
        with pytest.raises(UnsafeSQL, match="without this syntax"):
            slow.query("WITH n(i) AS (SELECT 1) SELECT i FROM n")
    finally:
        slow.close()


def test_missing_db(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        SQLiteDatabase(tmp_path / "none.db")


ROWS = [
    {"g": "a", "v": 1.0, "w": 2.0},
    {"g": "a", "v": 2.0, "w": 4.0},
    {"g": "b", "v": 5.0, "w": 9.0},
    {"g": "b", "v": 6.0, "w": 13.0},
]


def test_stats_steps() -> None:
    assert run_step(ROWS, Describe(op="describe", column="v"))["mean"] == 3.5
    grouped = run_step(ROWS, GroupAggregate(op="group_aggregate", by="g", column="v", agg="sum"))
    assert grouped == {"groups": {"a": 3.0, "b": 11.0}, "n_per_group": {"a": 2, "b": 2}}
    assert run_step(ROWS, Correlation(op="correlation", x="v", y="w"))["r"] > 0.95
    compared = run_step(
        ROWS, CompareMeans(op="compare_means", group_column="g", value_column="v", a="b", b="a")
    )
    assert compared["difference"] == 4.0 and 0 < compared["p_value"] < 0.05
    assert run_step([], Describe(op="describe", column="v")) == {"n": 0}
    assert run_step(ROWS[:2], Correlation(op="correlation", x="v", y="v"))["r"] is None
    flat = run_step(
        [{"g": "a", "v": 1}, {"g": "a", "v": 1}, {"g": "b", "v": 1}, {"g": "b", "v": 1}],
        CompareMeans(op="compare_means", group_column="g", value_column="v", a="a", b="b"),
    )
    assert flat["p_value"] is None
    assert (
        run_step(
            ROWS[:1],
            CompareMeans(op="compare_means", group_column="g", value_column="v", a="a", b="b"),
        )["p_value"]
        is None
    )
    with pytest.raises(StepError, match="not numeric"):
        run_step(ROWS, Describe(op="describe", column="g"))
    with pytest.raises(StepError, match="no column"):
        run_step(ROWS, GroupAggregate(op="group_aggregate", by="zz", column="v", agg="mean"))
    with pytest.raises(StepError, match="no column"):
        run_step(
            ROWS,
            CompareMeans(op="compare_means", group_column="zz", value_column="v", a="a", b="b"),
        )


@pytest.mark.parametrize(
    ("t", "df", "p"), [(2.0, 10, 0.0734), (0.5, 5, 0.6383), (3.5, 20, 0.0023), (0.0, 8, 1.0)]
)
def test_t_test_p_values(t: float, df: float, p: float) -> None:
    assert t_two_sided_p(t, df) == pytest.approx(p, abs=5e-4)


def test_fan_out_detection(db: Database) -> None:
    bad = (
        "SELECT c.region, SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.id"
        " JOIN customers c ON c.id = o.customer_id GROUP BY c.region"
    )
    assert "inflated" in (fan_out(db, bad) or "")
    assert (
        fan_out(
            db,
            "SELECT c.region, SUM(o.total) FROM orders o"
            " JOIN customers c ON c.id = o.customer_id GROUP BY c.region",
        )
        is None
    )
    assert fan_out(db, "SELECT region, COUNT(*) FROM customers GROUP BY region") is None
    assert (
        fan_out(db, "SELECT o.id, i.quantity FROM orders o JOIN order_items i ON i.order_id = o.id")
        is None
    )
    # Summing the many side is fine: those rows are not repeated.
    assert (
        fan_out(
            db,
            "SELECT o.id, SUM(i.quantity) FROM orders o"
            " JOIN order_items i ON i.order_id = o.id GROUP BY o.id",
        )
        is None
    )


def test_fan_out_skips_what_it_cannot_probe(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """A FROM subquery hides its table's name from the probe; the check stands aside rather than
    failing the whole question."""
    nested = (
        "SELECT region, SUM(total) FROM (SELECT customer_id, total FROM orders) AS o"
        " JOIN customers c ON c.id = o.customer_id GROUP BY region"
    )
    assert fan_out(db, db.query(nested).sql) is None

    def failing(sql: str) -> tuple[int, int]:
        raise QueryFailed("probe failed")

    monkeypatch.setattr(db, "count", failing)
    bad = (
        "SELECT c.region, SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.id"
        " JOIN customers c ON c.id = o.customer_id GROUP BY c.region"
    )
    assert fan_out(db, bad) is None


def test_other_checks(db: Database) -> None:
    assert truncated(db.query("SELECT 1 AS x FROM orders LIMIT 5")) is None
    findings = [
        {
            "step": {"op": "group_aggregate", "agg": "mean"},
            "result": {"n_per_group": {"x": 3, "y": 300}},
        },
        {"step": {"op": "group_aggregate", "agg": "sum"}, "result": {"n_per_group": {"x": 1}}},
        {
            "step": {"op": "compare_means", "a": "member", "b": "guest"},
            "result": {"n_a": 12, "n_b": 40},
        },
        {"step": {"op": "correlation"}, "result": {"n": 5}},
    ]
    assert small_groups(findings, 30) == [
        "group 'x' has only 3 rows",
        "'member' has only 12 rows",
        "correlation uses only 5 rows",
    ]
    assert (
        unsupported_numbers(
            "Revenue was 1,234.5 (12.5%) over 3 regions", {"r": 1234.5, "s": 0.125}, [{"n": 3}]
        )
        == []
    )
    assert unsupported_numbers("Revenue was 999", {"r": 1}) == ["999"]


def test_charts() -> None:
    rows = [{"region": "N", "revenue": 10.0}, {"region": "S", "revenue": 5.0}]
    assert chart_problems(ChartSpec(kind="none"), rows) == []
    assert chart_problems(ChartSpec(kind="bar", x="region", y="nope"), rows) == ["no column 'nope'"]
    assert chart_problems(ChartSpec(kind="bar", x="region"), rows) == ["x and y are required"]
    assert chart_problems(ChartSpec(kind="bar", x="revenue", y="region"), rows) == [
        "y column 'region' is not numeric"
    ]
    assert chart_problems(ChartSpec(kind="scatter", x="region", y="revenue"), rows) == [
        "a scatter plot needs a numeric x"
    ]
    spec = vega_lite(ChartSpec(kind="line", x="region", y="revenue", color="region"), rows)
    assert spec["encoding"]["x"]["type"] == "temporal" and spec["data"]["values"] == rows
    page = html_page("<b>Q</b>", "S", spec | {"title": "</script><script>alert(1)"}, ["c<1>"])
    assert "&lt;b&gt;Q" in page and "\\u003c/script>" in page and "c&lt;1&gt;" in page
    data = spec | {"data": {"values": [{"region": "<!--<script>", "revenue": 1}]}}
    script = html_page("Q", "S", data, []).split("vegaEmbed('#chart', ")[1]
    assert "<" not in script.split("</script>")[0]
    assert json.loads(script.split(");</script>")[0])["data"] == data["data"]
    assert "vegaEmbed" not in html_page("Q", "S", None, [])


async def test_offline_evals_pass() -> None:
    report = await evaluate()
    assert report.failures(THRESHOLDS) == [], report.render()


async def test_model_failure_gives_no_answer(db: Database) -> None:
    answer = await Analyst(ScriptedLLM({"query": [LLMError("down")]}), db).ask("q")
    assert answer.status == "no_answer" and "down" in answer.caveats[0]


async def test_a_failed_chart_keeps_the_answer(db: Database) -> None:
    mock = next(c for c in CASES if c["id"] == "answered-first-pass")["input"]["mock"]
    script = {k: list(v) for k, v in mock.items()}
    script["visualization"] = [LLMError("model unavailable")]
    answer = await Analyst(ScriptedLLM(script), db).ask("Which region brings in the most revenue?")
    assert answer.status == "answered" and answer.findings and answer.chart is None
    assert any("no chart" in c and "unavailable" in c for c in answer.caveats)


async def test_empty_result_skips_analysis_and_chart(db: Database) -> None:
    llm = ScriptedLLM(
        {
            "query": [{"sql": "SELECT region FROM customers WHERE region = 'Mars'"}],
            "writer": [{"summary": "No customers are in that region."}],
            "critic": [{"verdict": "ok"}],
        }
    )
    answer = await Analyst(llm, db).ask("customers on Mars?")
    assert answer.status == "answered" and answer.findings == [] and answer.chart is None


def test_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from teamcore import LLMSettings

    path = tmp_path / "demo.db"
    assert cli.main(["demo-db", str(path)]) == 0
    monkeypatch.setenv("ANALYST_DB", str(path))
    mock = next(c for c in CASES if c["id"] == "answered-first-pass")["input"]["mock"]
    monkeypatch.setattr(
        LLMSettings, "build", lambda self: ScriptedLLM({k: list(v) for k, v in mock.items()})
    )
    page = tmp_path / "answer.html"
    assert cli.main(["ask", "Which region brings in the most revenue?", "--html", str(page)]) == 0
    assert '"status": "answered"' in capsys.readouterr().out
    assert "vegaEmbed" in page.read_text()
    assert cli.main(["eval"]) == 0
