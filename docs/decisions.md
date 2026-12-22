# Decisions

## The core is vendored, and checked for drift

Each agent system lives in its own repository so it can be read, run and deployed alone. They
share `teamcore`. It is copied into `src/teamcore` (tests in `tests/core`) rather than installed
from another repository, so CI and Docker builds never depend on a second repo being reachable or
public. A published package was weighed and set aside for now: it would add a release step and a
second repository to every change, for code that changes together with the teams that use it.

`tests/core/core.sha256` records a checksum of every core file and `tests/core/test_vendored.py`
fails CI if this copy no longer matches it, so an edit can't slip in without being recorded. The
check is per repository: identical manifests are what show the copies agree. Change the core in
one repository, run `python scripts/sync_core.py --record`, then `python scripts/sync_core.py
../<other repo>` for each of the others.

## Models propose, code decides

No agent performs a side effect. Agents return pydantic objects; code validates them against
what was really retrieved, fetched or computed, and only code sends, submits, writes or deploys.
Prompts still ask for good behaviour, but no guarantee depends on a prompt being obeyed.

## Approvals bind to a hash and are single use

A boolean "approved" flag invites two bugs: acting on a payload that was edited after approval,
and acting twice when two workers pick up the same job. `ApprovalStore` stores a SHA-256 of the
canonical JSON payload. `consume()` is one conditional `UPDATE ... WHERE status = 'approved' AND
payload_hash = ? AND consumed_at IS NULL`, so it succeeds once, for the exact payload approved.
Side effects consume before they act: a crash can lose an action, which needs a fresh approval,
but can never repeat one.

## Structured output, validated anyway

The client asks for JSON-schema output when the server supports it, but every reply is validated
with pydantic regardless. A reply that fails validation goes back once with the error. One repair
fixes most formatting slips; more would let a confused model burn the budget.

## Retries live in the client, revisions live in the pipeline

Transport problems (429, 5xx, timeouts) are retried with backoff and jitter in the client.
Content problems (an ungrounded answer, a failing test, a critic's objection) are handled by the
pipeline with an explicit cap, because only the pipeline knows what a second attempt should change.

## Read-only SQL, three layers

The parser can be fooled by syntax it does not know; a read-only file handle does not stop
`load_extension`; an authorizer alone gives poor error messages. Together they are hard to get
past: sqlglot allows one SELECT over known tables, the connection is `mode=ro` with
`query_only`, and a SQLite authorizer denies every action but reads.

## The analyst picks steps, it does not run code

Letting a model write and execute Python gives it the machine. The analysis agent chooses from
typed steps (describe, group, correlate, compare means) that code computes, including a Welch
t-test written in plain Python, so the numbers in an answer come from code.

## Fan-out is measured

Rather than guess whether a join double-counts, the critic counts base-table rows before and
after the joins. If sums or averages over base columns would be inflated, the work goes back.

## Postgres through a role that can only read

The parser and a read-only session are the first two layers; the third has to be something the
model's SQL cannot talk its way past. On SQLite that is the authorizer. On Postgres it is the
database's own privileges: the analyst checks at connect time that its role cannot insert,
update, delete or truncate anything in the schema, and refuses to start if it can. A superuser
URL in the config is an easy mistake; this makes it a loud one.

## SQL inside strings is denied

Postgres has functions that run a query or read a table named in text (`query_to_xml`,
`table_to_xml_and_xmlschema` and the rest of the `*_to_xml*` family, `ts_stat`, `ts_rewrite`,
`dblink`). The table allowlist only sees the outer query, so those functions are denied by name,
along with everything under `pg_*` and `lo_*` (files, settings, server state).

## The API's state lives elsewhere

Rate-limit counters need a writable database, and the analysed database must never be written
to. They are kept apart: `DATABASE_URL` (or a local SQLite file) for the API's state,
`ANALYST_DATABASE_URL` for the data.

## Busy is an answer

Each question costs several model calls. A per-process cap on questions in flight bounds spend
and database load; callers past it wait briefly, then get 503 with `Retry-After` instead of a
pile-up that times out for everyone.

## Same data, same answers

The demo database is generated from a seed, so SQLite and Postgres hold identical rows and CI
runs the full eval set on both.

## Retries only when repeating is harmless

Every outbound call (model, Shopify, HubSpot, job boards, search, GitHub) goes through one retry
policy in `teamcore.http`. Reads and other idempotent calls retry 429s, 5xx, timeouts and dropped
connections with backoff, jitter and `Retry-After`. A `POST` that creates something is retried
only when it provably never took effect (the connection failed, or the server answered 429): after
a timeout or a 5xx it may already exist, and a second copy (a duplicate CRM record, note or pull
request) is worse than a reported error. Calls that are safe to repeat say so with
`idempotent=True`.

## Sign-ins are throttled per client address

Rate limits and failed sign-ins are counted per client address, never per credential: keyed by
the token, every wrong guess would start a fresh bucket. After 10 failed sign-ins in 5 minutes an
address gets 429, even with a correct token, counted in the database so it holds across replicas.
Behind a reverse proxy, start uvicorn with `--forwarded-allow-ips` (or `FORWARDED_ALLOW_IPS`) set
to the proxy's address so the real client address is used.

## Nothing blocks the event loop

SQLAlchemy and the stores are synchronous. Routes that touch them are plain functions, which
FastAPI runs in its thread pool; async code that needs the database (pipelines, the rate-limit
check) calls it through a worker thread. One slow query never stalls every other request.

## Lists are paged, startup is race-free, clients are closed

Every list endpoint takes `limit` (at most 500) and `offset`. Schemas are migrated under a lock
(next section), so several workers starting at once can't race to create the same table. HTTP
clients, pools and engines are closed when the service shuts down.

## Postgres through a pool, numbers as numbers

Postgres connections come from a small pool (`psycopg_pool`), checked before use and replaced when
the server drops them, so a database restart heals itself and questions run in parallel rather
than queueing on one connection. `NUMERIC` values (`AVG` of integers, `ROUND`, money columns)
arrive as `Decimal`; they are converted to floats so the analysis steps treat them as numbers.
The query agent is told which SQL dialect it is writing for.

## Schemas change through migrations

Tables used to be created with `create_all`, which adds missing tables but never changes one that
exists: a new column would silently be missing on every existing deployment. The core's tables
(approvals, rate limit windows) have an Alembic history in `src/teamcore/migrations` with its own
version table. It is part of the vendored core, identical in every repository. This team has no
tables of its own yet; a team history would sit next to its code with its own version table, as in
the other agent repos.

Stores migrate on first use (`DB_AUTO_MIGRATE`, on by default): on Postgres in one transaction under
an advisory lock, so replicas starting together take turns and the rest find nothing to do; on
SQLite through a lock file next to the database. Where the application's database role should not
change the schema, set `DB_AUTO_MIGRATE=false`, run `data-analyst db upgrade` as a release step, and
stores refuse to start against an older schema instead of failing on a missing column later.
`data-analyst db check` exits non-zero when a migration is pending.

The first revision of each history creates only missing tables, so databases made by `create_all`
before this change are taken over with no manual step. Tests build each schema from its migrations
on SQLite and Postgres and fail if the result differs from the table definitions in code, so a model
change without its migration can't merge.

The database being analysed is never migrated or changed: `data-analyst db` works only on the
API's own state database (`ANALYST_STATE_DB` or `DATABASE_URL`).
