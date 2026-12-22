"""Deterministic checks the critic runs before the model critic sees anything.

* **Join fan-out.** When a query joins tables and sums or averages, rows from the base table can
  be counted more than once. We count base-table rows before and after the joins; if the joins
  multiply them, the aggregate is likely inflated.
* **Small samples.** Any group or comparison with fewer than ``min_group`` rows is flagged.
* **Truncation.** A result that hit the row cap may be missing data.
* **Unsupported numbers.** Every number in the written summary must appear in the findings.
"""

from __future__ import annotations

import re
from typing import Any

from sqlglot import exp, parse_one

from .database import Database, QueryFailed, QueryResult, UnsafeSQL

_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?%?")


def fan_out(db: Database, sql: str) -> str | None:
    tree = parse_one(sql, read=db.dialect)
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None or not select.args.get("joins"):
        return None
    aggregates = list(select.find_all(exp.Sum, exp.Avg))
    if not aggregates:
        return None
    base = select.args.get("from")
    # Only a table named directly in FROM: a table inside a FROM subquery is not visible to the
    # probe below by its name, and that subquery's rows are not the table's rows anyway.
    base_table = base.this if base is not None and isinstance(base.this, exp.Table) else None
    if base_table is None or base_table.name.lower() not in db.tables:
        return None
    # Only aggregates over the base table's columns are inflated by its rows repeating.
    alias = base_table.alias_or_name
    table = db.tables[base_table.name.lower()]
    base_columns = {c.name.lower() for c in table.columns}

    def on_base(column: exp.Column) -> bool:
        return column.table == alias or (not column.table and column.name.lower() in base_columns)

    if not any(on_base(c) for a in aggregates for c in a.find_all(exp.Column)):
        return None
    key = table.key
    if key is None:  # no single-column key to count distinct rows by
        return None
    probe = select.copy()
    probe.set("group", None)
    probe.set("order", None)
    probe.set("limit", None)
    probe.set("having", None)
    count = exp.Count(this=exp.Star())
    distinct = exp.Count(this=exp.Distinct(expressions=[exp.column(key, table=alias)]))
    probe.set("expressions", [count, distinct])
    try:
        rows, unique = db.count(probe.sql(dialect=db.dialect))
    except (QueryFailed, UnsafeSQL):  # a check that can't run must not sink the answer
        return None
    if rows > unique:
        return (
            f"joins repeat {base_table.name} rows ({rows} rows for {unique} {base_table.name}),"
            " so SUM/AVG over its columns is inflated; aggregate before joining"
        )
    return None


def small_groups(findings: list[dict[str, Any]], min_group: int) -> list[str]:
    """Statistics (means, medians, correlations, comparisons) computed over too few rows.

    Sums and counts are left alone: they are usually over rows SQL already aggregated, where one
    row per group is expected and says nothing about sample size.
    """
    issues = []
    for finding in findings:
        step, result = finding.get("step", {}), finding.get("result", {})
        op = step.get("op")
        if op == "group_aggregate" and step.get("agg") in ("mean", "median"):
            issues += [
                f"group {name!r} has only {n} rows"
                for name, n in result.get("n_per_group", {}).items()
                if n < min_group
            ]
        if op == "compare_means":
            issues += [
                f"{step.get(side[-1])!r} has only {result[side]} rows"
                for side in ("n_a", "n_b")
                if result.get(side, min_group) < min_group
            ]
        if op == "correlation" and result.get("n", min_group) < min_group:
            issues.append(f"correlation uses only {result['n']} rows")
    return issues


def truncated(result: QueryResult) -> str | None:
    if result.truncated:
        return f"result hit the {len(result.rows)}-row cap; aggregate in SQL instead"
    return None


def _norm(token: str) -> str:
    return token.replace(",", "").rstrip("%").lstrip("-")


def unsupported_numbers(summary: str, *sources: Any) -> list[str]:
    known: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, int | float):
            for decimals in range(0, 5):
                known.add(_norm(f"{round(float(value), decimals):.{decimals}f}"))
                known.add(_norm(f"{round(float(value) * 100, decimals):.{decimals}f}"))  # as a %
            known.add(_norm(str(value)))
        elif isinstance(value, dict):
            for k, v in value.items():
                collect(k)
                collect(v)
        elif isinstance(value, list | tuple):
            for v in value:
                collect(v)
        elif isinstance(value, str):
            known.update(_norm(n) for n in _NUMBER.findall(value))

    for source in sources:
        collect(source)
    return [n for n in _NUMBER.findall(summary) if _norm(n) not in known]
