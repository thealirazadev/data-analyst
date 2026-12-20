"""Analysis steps the analysis agent can ask for, computed in plain Python.

The model picks steps and columns; it never runs code. Each step is a typed operation over the
query result, so the numbers in an answer come from here, not from the model.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class Describe(BaseModel):
    op: Literal["describe"]
    column: str


class GroupAggregate(BaseModel):
    op: Literal["group_aggregate"]
    by: str
    column: str
    agg: Literal["sum", "mean", "median", "count"]


class Correlation(BaseModel):
    op: Literal["correlation"]
    x: str
    y: str


class CompareMeans(BaseModel):
    op: Literal["compare_means"]
    group_column: str
    value_column: str
    a: str
    b: str


Step = Annotated[Describe | GroupAggregate | Correlation | CompareMeans, Field(discriminator="op")]


class AnalysisPlan(BaseModel):
    steps: list[Step] = Field(max_length=6)


class StepError(Exception):
    """The step names a column that is missing or not numeric."""


def _numbers(rows: list[dict[str, Any]], column: str) -> list[float]:
    if rows and column not in rows[0]:
        raise StepError(f"no column {column!r}")
    values = [r[column] for r in rows if r[column] is not None]
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in values):
        raise StepError(f"column {column!r} is not numeric")
    return [float(v) for v in values]


def _r(value: float) -> float:
    return round(value, 4)


def describe(rows: list[dict[str, Any]], step: Describe) -> dict[str, Any]:
    values = _numbers(rows, step.column)
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "mean": _r(statistics.fmean(values)),
        "median": _r(statistics.median(values)),
        "stdev": _r(statistics.stdev(values)) if len(values) > 1 else 0.0,
        "min": _r(min(values)),
        "max": _r(max(values)),
    }


def group_aggregate(rows: list[dict[str, Any]], step: GroupAggregate) -> dict[str, Any]:
    if rows and step.by not in rows[0]:
        raise StepError(f"no column {step.by!r}")
    _numbers(rows, step.column)
    groups: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if row[step.column] is not None:
            groups[str(row[step.by])].append(float(row[step.column]))
    fn = {"sum": math.fsum, "mean": statistics.fmean, "median": statistics.median, "count": len}[
        step.agg
    ]
    return {
        "groups": {k: _r(fn(v)) for k, v in sorted(groups.items())},  # type: ignore[operator]
        "n_per_group": {k: len(v) for k, v in sorted(groups.items())},
    }


def correlation(rows: list[dict[str, Any]], step: Correlation) -> dict[str, Any]:
    pairs = [
        (r[step.x], r[step.y])
        for r in rows
        if r.get(step.x) is not None and r.get(step.y) is not None
    ]
    xs = _numbers([{"v": p[0]} for p in pairs], "v")
    ys = _numbers([{"v": p[1]} for p in pairs], "v")
    if len(xs) < 3 or len(set(xs)) < 2 or len(set(ys)) < 2:
        return {"n": len(xs), "r": None}
    return {"n": len(xs), "r": _r(statistics.correlation(xs, ys))}


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta (Numerical Recipes 6.4)."""
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > 1e-30 else 1e-30)
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > 1e-30 else 1e-30)
        c = 1 + aa / c if abs(1 + aa / c) > 1e-30 else 1e-30
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > 1e-30 else 1e-30)
        c = 1 + aa / c if abs(1 + aa / c) > 1e-30 else 1e-30
        delta = d * c
        h *= delta
        if abs(delta - 1) < 1e-12:
            break
    return h


def t_two_sided_p(t: float, df: float) -> float:
    """Two-sided p-value of Student's t with ``df`` degrees of freedom."""
    x = df / (df + t * t)
    a, b = df / 2, 0.5
    front = (
        math.exp(
            math.lgamma(a + b)
            - math.lgamma(a)
            - math.lgamma(b)
            + a * math.log(x)
            + b * math.log(1 - x)
        )
        if 0 < x < 1
        else 0.0
    )
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    ibeta = (
        front * _betacf(a, b, x) / a
        if x < (a + 1) / (a + b + 2)
        else 1 - front * _betacf(b, a, 1 - x) / b
    )
    return min(1.0, max(0.0, ibeta))


def compare_means(rows: list[dict[str, Any]], step: CompareMeans) -> dict[str, Any]:
    if rows and step.group_column not in rows[0]:
        raise StepError(f"no column {step.group_column!r}")
    _numbers(rows, step.value_column)
    a = [
        float(r[step.value_column])
        for r in rows
        if str(r[step.group_column]) == step.a and r[step.value_column] is not None
    ]
    b = [
        float(r[step.value_column])
        for r in rows
        if str(r[step.group_column]) == step.b and r[step.value_column] is not None
    ]
    result: dict[str, Any] = {"n_a": len(a), "n_b": len(b)}
    if len(a) < 2 or len(b) < 2:
        return {**result, "difference": None, "p_value": None}
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    va, vb = statistics.variance(a) / len(a), statistics.variance(b) / len(b)
    result.update(mean_a=_r(ma), mean_b=_r(mb), difference=_r(ma - mb))
    if va + vb == 0:
        return {**result, "t": None, "p_value": None}
    t = (ma - mb) / math.sqrt(va + vb)
    df = (va + vb) ** 2 / ((va**2) / (len(a) - 1) + (vb**2) / (len(b) - 1))  # Welch-Satterthwaite
    return {**result, "t": _r(t), "df": _r(df), "p_value": _r(t_two_sided_p(t, df))}


def run_step(
    rows: list[dict[str, Any]], step: Describe | GroupAggregate | Correlation | CompareMeans
) -> dict[str, Any]:
    if isinstance(step, Describe):
        return describe(rows, step)
    if isinstance(step, GroupAggregate):
        return group_aggregate(rows, step)
    if isinstance(step, Correlation):
        return correlation(rows, step)
    return compare_means(rows, step)
