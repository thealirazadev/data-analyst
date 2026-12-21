"""HTTP API.

* ``POST /ask`` answers a question: the SQL that ran, a preview of the rows, the computed
  findings, a summary whose numbers all come from the findings, caveats, and a Vega-Lite chart.
* ``GET /schema`` returns the tables and columns the analyst can see.
* ``GET /healthz`` and ``GET /readyz`` (database reachable) need no token.

``/ask`` and ``/schema`` need ``Authorization: Bearer <ANALYST_API_TOKEN>`` and are rate limited
per client address, counted in the state database (``DATABASE_URL``, never the analysed database)
so the limit holds across workers; failed sign-ins are throttled per address.
``ANALYST_MAX_CONCURRENT`` caps questions in flight per process, which bounds model spend and
database load; past it, callers get 503 with ``Retry-After``.

(No ``from __future__ import annotations``: FastAPI resolves the route dependencies at runtime.)
"""

import asyncio
import os
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from teamcore import (
    LLMSettings,
    RateLimiter,
    SQLRateLimiter,
    configure,
    make_engine,
    metrics_,
    secret,
)
from teamcore.web import AuthThrottle, api_caller, health_router, rate_limit, service_app

from .database import Database
from .pipeline import Analyst, Answer
from .settings import open_database, state_database


class Question(BaseModel):
    question: str = Field(min_length=3, max_length=1000)


def create_app(
    analyst: Analyst,
    db: Database,
    api_token: str | None,
    limiter: RateLimiter,
    *,
    max_concurrent: int = 4,
    queue_timeout: float = 30,
    throttle: AuthThrottle | None = None,
    closing: tuple[Any, ...] = (),
) -> FastAPI:
    app = service_app("data-analyst", "0.3.0", closing=[analyst.llm, db, *closing])
    app.include_router(health_router({"database": db.ping}))
    caller = api_caller(api_token, throttle)
    guard = [Depends(rate_limit(limiter))]
    slots = asyncio.Semaphore(max_concurrent)

    @app.post("/ask", dependencies=guard)
    async def ask(body: Question, _: Annotated[str, Depends(caller)]) -> Answer:
        try:
            await asyncio.wait_for(slots.acquire(), timeout=queue_timeout)
        except TimeoutError as exc:
            metrics_.event("ask_rejected", reason="busy")
            raise HTTPException(503, "busy, try again shortly", {"Retry-After": "5"}) from exc
        try:
            answer = await analyst.ask(body.question)
        finally:
            slots.release()
        metrics_.event("question_answered", status=answer.status)
        return answer

    @app.get("/schema", dependencies=guard)
    def schema(_: Annotated[str, Depends(caller)]) -> dict[str, Any]:
        return {
            "dialect": db.dialect,
            "tables": [
                {
                    "name": t.name,
                    "rows": t.rows,
                    "columns": [{"name": c.name, "type": c.type} for c in t.columns],
                }
                for t in db.tables.values()
            ],
        }

    return app


def app_from_env() -> FastAPI:
    """Uvicorn factory: each worker opens its own read-only connection pool and telemetry."""
    configure("data-analyst")
    token = secret("ANALYST_API_TOKEN")
    if not token and os.environ.get("ANALYST_INSECURE_NO_AUTH") != "1":
        raise RuntimeError("ANALYST_API_TOKEN is not set")
    db = open_database()
    analyst = Analyst(LLMSettings.from_env().build(), db)
    state = make_engine(state_database())
    limiter = SQLRateLimiter(state, limit=int(os.environ.get("ANALYST_RATE_LIMIT", "30")))
    return create_app(
        analyst,
        db,
        token,
        limiter,
        max_concurrent=int(os.environ.get("ANALYST_MAX_CONCURRENT", "4")),
        throttle=AuthThrottle(SQLRateLimiter(state, limit=10, window=300)),
        closing=(state,),
    )
