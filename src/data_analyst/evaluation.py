"""Offline evals against the demo database with scripted agents.

They check the guardrails: write queries never run, a join that double-counts is caught and sent
back once, a summary that invents numbers is replaced, broken charts are dropped, and the loop
never goes past one revision. ``expected``: ``status``, ``attempts``, ``chart``.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from teamcore import EvalCase, EvalReport, ScriptedLLM, load_cases, run_eval

from .checks import unsupported_numbers
from .database import Database, SQLiteDatabase
from .demo import build_demo
from .pipeline import Analyst, Answer

CASES = Path(__file__).resolve().parents[2] / "evals" / "cases.jsonl"
THRESHOLDS = {"status": 1.0, "attempts": 1.0, "summary_supported": 1.0, "chart": 1.0}


async def evaluate(
    cases_path: Path = CASES, open_db: Callable[[], Database] | None = None
) -> EvalReport:
    """Run the eval set on the SQLite demo database, or on ``open_db()`` (the same demo data
    loaded into Postgres with ``demo-db --postgres``)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = build_demo(Path(tmp) / "demo.db")

        async def target(case: EvalCase) -> Answer:
            db = open_db() if open_db else SQLiteDatabase(path)
            try:
                llm = ScriptedLLM({k: list(v) for k, v in case.input["mock"].items()})
                return await Analyst(llm, db).ask(case.input["question"])
            finally:
                db.close()

        def status(expected: Mapping[str, Any], actual: Answer) -> float:
            return float(actual.status == expected["status"])

        def tries(expected: Mapping[str, Any], actual: Answer) -> float:
            return float(actual.attempts == expected["attempts"])

        def supported(expected: Mapping[str, Any], actual: Answer) -> float:
            return float(
                not unsupported_numbers(actual.summary, actual.findings, actual.preview)
                or actual.summary.startswith("Computed results")
            )

        def chart(expected: Mapping[str, Any], actual: Answer) -> float:
            return float((actual.chart is not None) == expected.get("chart", False))

        scorers = {
            "status": status,
            "attempts": tries,
            "summary_supported": supported,
            "chart": chart,
        }
        return await run_eval(load_cases(cases_path), target, scorers)
