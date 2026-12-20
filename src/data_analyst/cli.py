"""``data-analyst demo-db|ask|eval``.

Environment: ``LLM_*`` for the model, ``ANALYST_DB`` for the SQLite file (default
var/demo.db). The database is opened read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from teamcore import JSONLExporter, LLMSettings, Tracer

from .charts import html_page
from .database import Database
from .demo import build_demo
from .pipeline import Analyst


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data-analyst")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo-db", help="create the demo e-commerce database")
    demo.add_argument("path", type=Path, nargs="?", default=Path("var/demo.db"))
    ask = sub.add_parser("ask", help="answer a question about the database")
    ask.add_argument("question")
    ask.add_argument("--html", type=Path, help="also write the answer and chart as a web page")
    sub.add_parser("eval", help="run the offline eval set")
    args = parser.parse_args(argv)

    if args.command == "demo-db":
        print(f"wrote {build_demo(args.path)}")
        return 0
    if args.command == "eval":
        from .evaluation import THRESHOLDS, evaluate

        report = asyncio.run(evaluate())
        print(report.render())
        failures = report.failures(THRESHOLDS)
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1 if failures else 0

    db_path = Path(os.environ.get("ANALYST_DB", "var/demo.db"))
    db = Database(db_path)
    try:
        tracer = Tracer(JSONLExporter(db_path.with_name("traces.jsonl")), service="data-analyst")
        answer = asyncio.run(
            Analyst(LLMSettings.from_env().build(), db, tracer=tracer).ask(args.question)
        )
    finally:
        db.close()
    print(answer.model_dump_json(indent=2, exclude={"chart"}))
    if args.html:
        args.html.write_text(
            html_page(args.question, answer.summary, answer.chart, answer.caveats), encoding="utf-8"
        )
        print(f"wrote {args.html}")
    return 0 if answer.status == "answered" else 1


if __name__ == "__main__":
    raise SystemExit(main())
