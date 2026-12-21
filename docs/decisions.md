# Decisions

## The core is vendored

Each agent system lives in its own repository so it can be read, run and deployed alone. They
share `teamcore` (about 600 lines). It is copied into `src/teamcore` rather than installed from
another repository, so CI and Docker builds never depend on a second repo being reachable or
public. The copies are identical; a change is made once and copied to all five. Publishing it as
a package is the next step once its API settles.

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

Postgres has functions that run a query given as text (`query_to_xml`, `ts_stat`, `dblink`).
The table allowlist only sees the outer query, so those functions are denied by name, along with
everything under `pg_*` and `lo_*` (files, settings, server state).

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
