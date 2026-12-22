"""Question to answer: SQL, read-only run, typed analysis, critique (one send-back), chart.

The critic combines deterministic checks (join fan-out, truncation, small samples, numbers in the
summary that the findings do not contain) with a model reviewer. Anything it finds triggers one
revision; whatever is still wrong after that is shown to the reader as a caveat, not hidden.

Queries and checks run in a worker thread, so a slow query never stalls the server's other
questions.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from teamcore import (
    LLM,
    Agent,
    AgentOutputError,
    Budget,
    BudgetExceeded,
    LLMError,
    RunContext,
    Tracer,
    as_prompt,
    attempts,
)

from .charts import ChartSpec, chart_problems, vega_lite
from .checks import fan_out, small_groups, truncated, unsupported_numbers
from .database import Database, QueryFailed, QueryResult, UnsafeSQL
from .stats import AnalysisPlan, StepError, run_step


class SQLQuery(BaseModel):
    sql: str
    reasoning: str = ""


class Summary(BaseModel):
    summary: str = Field(description="Two to four sentences answering the question")


class Critique(BaseModel):
    verdict: Literal["ok", "revise"]
    issues: list[str] = Field(default_factory=list)


class Answer(BaseModel):
    question: str
    status: Literal["answered", "no_answer"]
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    preview: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    caveats: list[str] = Field(default_factory=list)
    chart: dict[str, Any] | None = None
    attempts: int = 0
    trace_id: str = ""


QUERY = Agent(
    "query",
    """Write one SELECT that answers the question from the schema, in the SQL dialect the schema
names (SQLite or Postgres). Aggregate in SQL
(GROUP BY) rather than returning raw rows. When joining a one-to-many table, aggregate the many
side in a subquery first so totals are not counted twice. Read-only; one statement.""",
    SQLQuery,
)
ANALYSIS = Agent(
    "analysis",
    """Choose up to six analysis steps over the query result that answer the question:
describe a numeric column, aggregate by a group, correlate two numeric columns, or compare
the means of two groups. Use only the columns listed.""",
    AnalysisPlan,
)
WRITER = Agent(
    "writer",
    """Answer the question in two to four plain sentences using only the numbers in the
findings and result. Say how sure the evidence lets you be. No numbers that are not there.""",
    Summary,
)
CRITIC = Agent(
    "critic",
    """You review an analysis before it reaches a decision-maker. Check: does the SQL answer
the question asked; are joins or filters wrong; is the sample too small; does the summary claim
more than the findings show (causation from correlation, a difference that is not significant).
Say ok, or revise with specific issues.""",
    Critique,
)
CHART = Agent(
    "visualization",
    """Pick one chart that best shows the answer: bar for categories, line for time, scatter for
two numeric measures, or none. Use column names exactly as listed.""",
    ChartSpec,
)


def _fallback_summary(findings: list[dict[str, Any]]) -> str:
    parts = [f"{f['step']['op']}: {json.dumps(f['result'])}" for f in findings if "result" in f]
    return "Computed results (summary withheld for quoting unsupported numbers): " + "; ".join(
        parts
    )


class Analyst:
    def __init__(
        self,
        llm: LLM,
        db: Database,
        *,
        tracer: Tracer | None = None,
        min_group: int = 30,
        max_model_calls: int = 14,
    ) -> None:
        self.llm = llm
        self.db = db
        self.tracer = tracer or Tracer(service="data-analyst")
        self.min_group = min_group
        self.max_model_calls = max_model_calls

    async def ask(self, question: str) -> Answer:
        ctx = RunContext(self.llm, self.tracer, Budget(max_calls=self.max_model_calls))
        with self.tracer.span("question") as span:
            ctx.run_id = span.trace_id
            try:
                answer = await self._ask(ctx, question)
            except (AgentOutputError, BudgetExceeded, LLMError) as exc:
                answer = Answer(question=question, status="no_answer", caveats=[str(exc)])
            answer.trace_id = ctx.run_id
            span.set(status=answer.status, attempts=answer.attempts, caveats=len(answer.caveats))
            return answer

    async def _ask(self, ctx: RunContext, question: str) -> Answer:
        feedback: list[str] = []
        state: dict[str, Any] = {}
        tries = 0
        for attempt in attempts(2):  # the first pass plus one send-back
            tries = attempt
            prompt = as_prompt(schema=self.db.schema_text(), question=question)
            if feedback:
                prompt += "\n\n" + as_prompt(fix_these=feedback, previous_sql=state.get("sql", ""))
            query = await QUERY.run(ctx, prompt)
            try:
                with self.tracer.span("sql") as span:
                    result = await asyncio.to_thread(self.db.query, query.sql)
                    span.set(
                        sql=result.sql, rows=len(result.rows), seconds=round(result.seconds, 3)
                    )
            except (UnsafeSQL, QueryFailed) as exc:
                feedback = [f"the query was rejected or failed: {exc}"]
                state = {"sql": query.sql, "error": str(exc)}
                continue
            findings = await self._analyse(ctx, question, result)
            summary = (await WRITER.run(ctx, self._context(question, result, findings))).summary
            blocking, advisory = await asyncio.to_thread(self._checks, result, findings, summary)
            critique = await CRITIC.run(
                ctx,
                self._context(question, result, findings)
                + "\n\n"
                + as_prompt(summary=summary, automatic_checks=blocking + advisory),
            )
            reviewer = critique.issues if critique.verdict == "revise" else []
            state = {
                "sql": result.sql,
                "result": result,
                "findings": findings,
                "summary": summary,
                "issues": blocking + advisory + reviewer,
            }
            if critique.verdict == "ok" and not blocking:
                break
            feedback = state["issues"]

        if "result" not in state:
            return Answer(
                question=question,
                status="no_answer",
                sql=state.get("sql"),
                caveats=[state.get("error", "no usable query")],
                attempts=tries,
            )
        result = state["result"]
        summary = state["summary"]
        if unsupported_numbers(summary, state["findings"], result.rows):
            summary = _fallback_summary(state["findings"])
        caveats = list(dict.fromkeys(state["issues"]))
        try:
            chart = await self._chart(ctx, question, result)
        except (AgentOutputError, BudgetExceeded, LLMError) as exc:
            # The chart is optional: a failure here must not throw away a checked answer.
            chart = None
            caveats.append(f"no chart: {exc}")
        return Answer(
            question=question,
            status="answered",
            sql=result.sql,
            columns=result.columns,
            preview=result.rows[:20],
            findings=state["findings"],
            summary=summary,
            caveats=caveats,
            chart=chart,
            attempts=tries,
        )

    async def _analyse(
        self, ctx: RunContext, question: str, result: QueryResult
    ) -> list[dict[str, Any]]:
        if not result.rows:
            return []
        plan = await ANALYSIS.run(
            ctx, as_prompt(question=question, columns=result.columns, sample=result.rows[:20])
        )
        findings: list[dict[str, Any]] = []
        for step in plan.steps:
            try:
                findings.append({"step": step.model_dump(), "result": run_step(result.rows, step)})
            except StepError as exc:
                findings.append({"step": step.model_dump(), "error": str(exc)})
        return findings

    def _context(self, question: str, result: QueryResult, findings: list[dict[str, Any]]) -> str:
        return as_prompt(
            question=question, sql=result.sql, rows=result.rows[:50], findings=findings
        )

    def _checks(
        self, result: QueryResult, findings: list[dict[str, Any]], summary: str
    ) -> tuple[list[str], list[str]]:
        """(blocking, advisory). Blocking issues make the answer wrong and trigger a revision;
        advisory ones (small samples) only qualify it and are shown as caveats."""
        blocking = []
        if problem := fan_out(self.db, result.sql):
            blocking.append(problem)
        if problem := truncated(result):
            blocking.append(problem)
        if numbers := unsupported_numbers(summary, findings, result.rows):
            blocking.append(f"summary quotes numbers not in the findings: {numbers}")
        return blocking, small_groups(findings, self.min_group)

    async def _chart(
        self, ctx: RunContext, question: str, result: QueryResult
    ) -> dict[str, Any] | None:
        if not result.rows:
            return None
        spec = await CHART.run(
            ctx, as_prompt(question=question, columns=result.columns, sample=result.rows[:10])
        )
        if spec.kind == "none" or chart_problems(spec, result.rows):
            return None
        return vega_lite(spec, result.rows)
