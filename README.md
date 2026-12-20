# data-analyst

A data analysis team: you ask in plain language; it writes SQL, runs it read-only, computes
statistics in code, has a critic check the work, and answers with a summary and a chart.

```mermaid
flowchart LR
    Q[Question] --> QA[Query agent<br/>SQL]
    QA --> G{SQL guard<br/>one SELECT, known tables,<br/>limit added}
    G -- refused --> QA
    G --> DB[(Read-only connection<br/>authorizer + timeout)]
    DB --> AN[Analysis agent<br/>picks typed steps]
    AN --> ST[Stats in code<br/>describe, group, correlate, Welch t]
    ST --> W[Writer agent]
    W --> CR{Critic<br/>fan-out, truncation, small n,<br/>invented numbers + review}
    CR -- send back once --> QA
    CR --> VZ[Visualization agent] --> VL{Spec checked<br/>against columns}
    VL --> A[Answer: summary, caveats,<br/>Vega-Lite chart, HTML]
```

## Guardrails

- **Read-only, three ways.** sqlglot allows exactly one SELECT (CTEs and unions included) over
  known tables, with no `load_extension`/`readfile`/`writefile`, and adds or lowers a row limit;
  syntax the rewrite would silently drop is refused. The connection is opened `mode=ro` with
  `PRAGMA query_only`, and a SQLite authorizer denies everything but reads. A progress handler
  stops long queries.
- **The model never runs code.** The analysis agent picks typed steps; code computes them,
  including a Welch t-test with a p-value from the incomplete beta function.
- **The critic checks real failure modes.** Join fan-out is measured, not guessed: the critic
  counts base-table rows before and after the joins, and if sums or averages over base columns
  would be inflated, the work goes back. It also flags truncated results, statistics over fewer
  than 30 rows, and any number in the summary that isn't in the findings.
- **One send-back.** Whatever is still wrong after the revision is shown as a caveat. A summary
  that still invents numbers is replaced by the computed results.
- **Charts are validated** against the result's columns and types; a broken spec is dropped.

## Run it

```bash
uv run data-analyst demo-db                      # var/demo.db: customers, products, orders
uv run data-analyst ask "Do members spend more per order than guests?" --html answer.html
ANALYST_DB=/path/to/your.db uv run data-analyst ask "..."
```

## Evals

Cases against the demo database: a clean answer, a double-counting join sent back, a write
query refused then fixed, no safe query at all, invented numbers withheld, a two-group
comparison, the critic's revise cap, and a broken chart dropped.

## Setup

```bash
uv sync
uv run pytest                      # 76 tests, no network or API key needed
uv run data-analyst eval                  # offline eval set
cp .env.example .env               # then set LLM_* to use a real model
docker build -t data-analyst . && docker run --rm data-analyst eval
```

## Under the hood: teamcore

`src/teamcore` is the small core shared by all five agent repos. It is vendored (copied in) so
this repo's tests, CI and image depend on nothing outside it.

- **Models propose, code decides.** An `Agent` takes instructions and returns one validated
  pydantic object; a reply that fails validation goes back once with the error. Agents never act.
  Code checks their output against what was really retrieved, fetched or computed, and only code
  performs side effects.
- **Approvals are a gate in code.** `ApprovalStore.consume(request_id, payload)` succeeds only if
  a named person approved that exact payload (it is bound to a SHA-256 of it) and nobody has used
  the approval. Editing after approval voids it; consuming is one conditional `UPDATE`, so two
  workers can't both act.
- **Budgets.** Every run has a cap on model calls (and optionally tokens); revise loops have
  fixed caps on top.
- **Tracing.** Each run is a tree of spans with OpenTelemetry's fields (agent calls with token
  counts, tool calls, checks, side effects), written as JSON lines after emails, phone numbers
  and card-like numbers are masked.
- **Any OpenAI-compatible model.** `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY` select OpenAI,
  [llm-gateway](https://github.com/thealirazadev/llm-gateway), vLLM or Ollama. Rate limits and
  server errors are retried with backoff and `Retry-After`.
- **Offline tests and evals.** `ScriptedLLM` replays fixed replies per agent, so every test and
  eval runs in CI with no network or API key.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # strict
uv run pytest --cov=data_analyst --cov=teamcore
```

CI runs lint and strict typing, the tests on Python 3.12 and 3.13 with a 95% coverage floor, the
eval set, and a Docker build that runs the evals inside the image.

## Related

Five agent systems built on the same core:

- [support-desk](https://github.com/thealirazadev/support-desk): triage, grounded answers, safe order lookups, human escalation
- [lead-research](https://github.com/thealirazadev/lead-research): public-web prospecting, evidence-checked scoring, approved outreach
- [job-apply](https://github.com/thealirazadev/job-apply): fit scoring, fact-checked CVs and cover letters, approved submission
- [dev-team](https://github.com/thealirazadev/dev-team): plan, build, test, capped fixer, reviewed deploys

## License

MIT
