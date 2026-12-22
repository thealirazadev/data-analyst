# data-analyst

A data analysis team: you ask in plain language; it writes SQL, runs it read-only on Postgres or
SQLite, computes statistics in code, has a critic check the work, and answers with a summary and
a chart, from the command line or an HTTP API.

```mermaid
flowchart LR
    Q[Question] --> QA[Query agent<br/>SQL]
    QA --> G{SQL guard<br/>one SELECT, known tables,<br/>limit added}
    G -- refused --> QA
    G --> DB[(Read-only session<br/>Postgres role with SELECT only,<br/>or SQLite authorizer; timeout)]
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
  known tables, with no `SELECT INTO`, no row locks, no schema-qualified names and no dangerous
  functions, and adds or lowers a row limit; syntax the rewrite would silently drop is refused.
  On Postgres the denied functions include everything that reads files, changes settings, writes
  sequences or reads a query or table named in a string (`pg_*`, `lo_*`, `set_config`, the
  `*_to_xml*` family, `ts_stat`, `ts_rewrite`, `dblink`), because a name inside a string would skip
  the table check.
  Then the session is read-only: Postgres sessions start with `default_transaction_read_only` and
  a `statement_timeout`; SQLite opens the file `mode=ro` with `PRAGMA query_only`.
  Below that, the database itself refuses: the Postgres role must hold no write privilege on any
  table (connecting fails otherwise), and a SQLite authorizer denies everything but reads.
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
ANALYST_DATABASE_URL=postgresql://analyst_ro:...@db/analytics uv run data-analyst ask "..."
```

For Postgres, connect as a role that can only read; the analyst refuses a role that can write.
The role's grants are also the last word on what can be read, so grant it only the tables the
analyst should see:

```sql
CREATE ROLE analyst_ro LOGIN PASSWORD '...';
GRANT USAGE ON SCHEMA public TO analyst_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO analyst_ro;
```

`data-analyst demo-db --postgres <owner url> --grant-to analyst_ro` loads the demo data into
Postgres and grants that role read access.

### HTTP API

```bash
ANALYST_API_TOKEN=change-me uv run data-analyst serve --workers 2
curl -H "Authorization: Bearer $ANALYST_API_TOKEN" -H 'content-type: application/json' \
  -d '{"question":"Which region brings in the most revenue?"}' http://127.0.0.1:8000/ask
```

| Route | Auth | What it does |
| --- | --- | --- |
| `POST /ask` | bearer | The SQL that ran, a preview of the rows, computed findings, the summary, caveats and a Vega-Lite chart |
| `GET /schema` | bearer | Tables and columns the analyst can see |
| `GET /healthz`, `GET /readyz` | none | Liveness, and readiness (database reachable) |

Requests are rate limited per client address (`ANALYST_RATE_LIMIT` per minute), and failed sign-ins
are throttled per address, both counted in a separate state database so they hold across workers;
the analysed database is never written to. Postgres is read through a small pool of read-only
connections that heals itself after a restart.
`ANALYST_MAX_CONCURRENT` caps questions in flight per process, which bounds model spend and
database load; past it, callers get 503 with `Retry-After`.

With Postgres (data loaded as its owner, the API reading as `analyst_ro`), and optionally the
OpenTelemetry collector and Prometheus with the alert rules in `deploy/`:

```bash
cp .env.example .env              # set LLM_*, ANALYST_API_TOKEN, POSTGRES_PASSWORD, ANALYST_RO_PASSWORD
docker compose up --build         # see docker-compose.yml for loading the demo data
```

## Integrations

| Piece | Production | Demo and tests |
| --- | --- | --- |
| Database | Postgres through a read-only role, schema chosen with `ANALYST_SCHEMA` | SQLite opened read-only; CI also runs the whole eval set on Postgres |
| API | FastAPI with bearer auth, rate limits, a concurrency cap, `serve --workers N` | in-process tests and a concurrent load test |
| Telemetry | OTLP to any OpenTelemetry collector | JSON lines in `var/traces.jsonl` |

## Load testing

`tests/test_production.py` sends 120 concurrent questions through the real app with a fixed
model reply on every CI run, to catch blocking calls and lock contention. For real load:

```bash
uv run --with locust locust -f load/locustfile.py --host http://127.0.0.1:8000
```

Every question costs model calls, so point `LLM_BASE_URL` at a cheap model or a stub for
capacity runs.

## What still needs your credentials

- `LLM_*`: a model endpoint and key. The evals check the guards, the statistics and the critic
  with scripted model replies; how well a given model writes SQL for your schema is only measured
  once it runs on your key.
- `ANALYST_DATABASE_URL`: your database, through a read-only role.

## Evals

Cases against the demo database: a clean answer, a double-counting join sent back, a write
query refused then fixed, no safe query at all, invented numbers withheld, a two-group
comparison, the critic's revise cap, and a broken chart dropped.

## Setup

```bash
uv sync
uv run pytest                      # no network or API key needed
uv run data-analyst eval                  # offline eval set
cp .env.example .env               # then set LLM_* to use a real model
docker build -t data-analyst . && docker run --rm data-analyst eval
```

## Under the hood: teamcore

`src/teamcore` is the small core shared by all five agent repos. It is vendored (copied in, the
same in every repo) so this repo's tests, CI and image depend on nothing outside it. A test fails
if this copy changes without its recorded checksums (`tests/core/core.sha256`, the same file in
every repo); `scripts/sync_core.py` records a change and copies it across.

- **Models propose, code decides.** An `Agent` takes instructions and returns one validated
  pydantic object; a reply that fails validation goes back once with the error. Agents never act.
  Code checks their output against what was really retrieved, fetched or computed, and only code
  performs side effects.
- **Approvals are a gate in code.** `ApprovalStore.consume(request_id, payload)` succeeds only if
  a named person approved that exact payload (bound to its SHA-256) and nobody has used the
  approval. Editing after approval voids it; consuming is one conditional `UPDATE`, so two workers
  can't both act. Reviewers decide in a web screen or over a JSON API (see below).
- **Storage on SQLite or Postgres.** Every store uses SQLAlchemy Core. `DATABASE_URL` takes a
  SQLite path for one host or a `postgresql://` URL for anything shared; CI runs the store tests on
  both.
- **Schema migrations.** Alembic histories for the core's tables, applied on first use under a lock
  or as a release step with `data-analyst db upgrade` (`DB_AUTO_MIGRATE=false`). Tests fail if the
  migrations and the table definitions disagree.
- **Budgets and caps.** Every run has a cap on model calls (and optionally tokens); revise loops
  have fixed caps on top. The model client caps in-flight calls per process.
- **Retries where they belong.** Model and third-party HTTP calls retry 429s, 5xx and timeouts
  with backoff, jitter and `Retry-After`; other errors fail at once with the status. A request that
  creates something is never repeated once it may have taken effect.
- **Observability.** Every step is a span and every model call records latency, tokens and outcome.
  Set `OTEL_EXPORTER_OTLP_ENDPOINT` and traces and metrics go to any OpenTelemetry collector;
  `deploy/` has a collector config, a Prometheus config and alert rules. Emails, phone numbers and
  card-like numbers are masked before anything leaves the process.
- **Secrets from files.** Any secret setting also reads `<NAME>_FILE` (Docker and Kubernetes
  secrets), which wins over the variable.
- **HTTP services.** Shared building blocks: bearer auth, rate limits and failed sign-in throttling
  per client address stored in the database (so they hold across replicas), paged lists, routes
  that never block the event loop, `/healthz` and `/readyz`, and strict security headers.
- **Any OpenAI-compatible model.** `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY` select OpenAI,
  [llm-gateway](https://github.com/thealirazadev/llm-gateway), vLLM or Ollama.
- **Offline tests and evals.** `ScriptedLLM` replays fixed replies per agent, so every test and
  eval runs in CI with no network or API key.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # strict
uv run pytest --cov=data_analyst --cov=teamcore
```

CI runs lint and strict typing, the tests on Python 3.12 and 3.13 against Postgres (including
the whole eval set through a read-only role) with a 95% coverage floor, the eval set, a Docker
build that runs the evals inside the image, and an audit of every locked dependency. Set
`TEST_DATABASE_URL` to an owner's URL to run the Postgres tests locally.

## Related

Five agent systems built on the same core:

- [support-desk](https://github.com/thealirazadev/support-desk): triage, grounded answers, safe order lookups, human escalation
- [lead-research](https://github.com/thealirazadev/lead-research): public-web prospecting, evidence-checked scoring, approved outreach
- [job-apply](https://github.com/thealirazadev/job-apply): fit scoring, fact-checked CVs and cover letters, approved submission
- [dev-team](https://github.com/thealirazadev/dev-team): plan, build, test, capped fixer, reviewed deploys

## License

MIT
