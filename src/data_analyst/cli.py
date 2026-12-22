"""The ``data-analyst`` command line: demo-db, ask, serve, eval, db.

Environment (see .env.example): ``LLM_*`` for the model; ``ANALYST_DATABASE_URL`` for Postgres
(a read-only role) or ``ANALYST_DB`` for a SQLite file (default var/demo.db); ``ANALYST_API_TOKEN``
for ``serve``. The analysed database is always opened read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from teamcore import JSONLExporter, LLMSettings, Tracer, configure, make_engine, schema

from . import settings
from .charts import html_page
from .demo import build_demo, build_demo_postgres
from .pipeline import Analyst


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data-analyst")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo-db", help="create the demo e-commerce database")
    demo.add_argument("path", type=Path, nargs="?", default=Path("var/demo.db"))
    demo.add_argument("--postgres", metavar="URL", help="load it into Postgres instead (owner URL)")
    demo.add_argument("--schema", default="public")
    demo.add_argument("--grant-to", metavar="ROLE", help="read-only role to grant SELECT to")
    ask = sub.add_parser("ask", help="answer a question about the database")
    ask.add_argument("question")
    ask.add_argument("--html", type=Path, help="also write the answer and chart as a web page")
    serve = sub.add_parser("serve", help="HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workers", type=int, default=1)
    sub.add_parser("eval", help="run the offline eval set")
    schema.add_cli(sub)
    args = parser.parse_args(argv)

    if args.command == "demo-db":
        if args.postgres:
            where = build_demo_postgres(args.postgres, schema=args.schema, reader=args.grant_to)
            print(f"wrote {where}")
        else:
            print(f"wrote {build_demo(args.path)}")
        return 0
    if args.command == "serve":
        import uvicorn

        uvicorn.run(
            "data_analyst.api:app_from_env",
            factory=True,
            host=args.host,
            port=args.port,
            workers=args.workers,
            proxy_headers=True,
        )
        return 0
    if args.command == "eval":
        from .evaluation import THRESHOLDS, evaluate

        report = asyncio.run(evaluate())
        print(report.render())
        failures = report.failures(THRESHOLDS)
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1 if failures else 0

    if args.command == "db":
        # The API's own state (rate limits); the analysed database is never changed.
        engine = make_engine(settings.state_database())
        try:
            return schema.run_cli(args, engine, (schema.CORE,))
        finally:
            engine.dispose()

    configure("data-analyst")
    db = settings.open_database()
    try:
        var = Path(os.environ.get("ANALYST_VAR_DIR", "var"))
        var.mkdir(parents=True, exist_ok=True)
        tracer = Tracer(JSONLExporter(var / "traces.jsonl"), service="data-analyst")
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
