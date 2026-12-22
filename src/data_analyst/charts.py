"""Chart specs as Vega-Lite, validated against the result columns, plus a standalone HTML page."""

from __future__ import annotations

import html
import json
from typing import Any, Literal

from pydantic import BaseModel, Field


class ChartSpec(BaseModel):
    kind: Literal["bar", "line", "scatter", "none"]
    x: str | None = None
    y: str | None = None
    color: str | None = Field(None, description="Optional column to split series by")
    title: str = ""


def _numeric(rows: list[dict[str, Any]], column: str) -> bool:
    values = [r[column] for r in rows if r.get(column) is not None]
    return bool(values) and all(
        isinstance(v, int | float) and not isinstance(v, bool) for v in values
    )


def chart_problems(spec: ChartSpec, rows: list[dict[str, Any]]) -> list[str]:
    if spec.kind == "none":
        return []
    columns = set(rows[0]) if rows else set()
    problems = [
        f"no column {name!r}"
        for name in (spec.x, spec.y, spec.color)
        if name is not None and name not in columns
    ]
    if spec.x is None or spec.y is None:
        problems.append("x and y are required")
    if not problems and spec.y is not None and not _numeric(rows, spec.y):
        problems.append(f"y column {spec.y!r} is not numeric")
    if (
        not problems
        and spec.kind == "scatter"
        and spec.x is not None
        and not _numeric(rows, spec.x)
    ):
        problems.append("a scatter plot needs a numeric x")
    return problems


def vega_lite(
    spec: ChartSpec, rows: list[dict[str, Any]], max_points: int = 1000
) -> dict[str, Any]:
    assert spec.x and spec.y
    x_type = (
        "quantitative"
        if _numeric(rows, spec.x)
        else ("temporal" if spec.kind == "line" else "nominal")
    )
    encoding: dict[str, Any] = {
        "x": {"field": spec.x, "type": x_type},
        "y": {"field": spec.y, "type": "quantitative"},
    }
    if spec.color:
        encoding["color"] = {"field": spec.color, "type": "nominal"}
    mark = {"bar": "bar", "line": {"type": "line", "point": True}, "scatter": "point"}[spec.kind]
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": spec.title,
        "data": {"values": rows[:max_points]},
        "mark": mark,
        "encoding": encoding,
        "width": "container",
    }


def html_page(title: str, summary: str, chart: dict[str, Any] | None, caveats: list[str]) -> str:
    body = f"<h1>{html.escape(title)}</h1><p>{html.escape(summary)}</p>"
    if caveats:
        body += (
            "<h2>Caveats</h2><ul>"
            + "".join(f"<li>{html.escape(c)}</li>" for c in caveats)
            + "</ul>"
        )
    script = ""
    if chart is not None:
        body += '<div id="chart" style="width:100%"></div>'
        # No "<" at all inside the script: "</script>" would end it early, and "<!--" followed
        # by "<script" in a data value would keep our own "</script>" from closing it.
        payload = json.dumps(chart).replace("<", "\\u003c")
        script = (
            '<script src="https://cdn.jsdelivr.net/npm/vega@5"></script>'
            '<script src="https://cdn.jsdelivr.net/npm/vega-lite@5"></script>'
            '<script src="https://cdn.jsdelivr.net/npm/vega-embed@6"></script>'
            f"<script>vegaEmbed('#chart', {payload});</script>"
        )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title></head>"
        "<body style='font-family:system-ui;max-width:860px;margin:2rem auto'>"
        f"{body}{script}</body></html>"
    )
