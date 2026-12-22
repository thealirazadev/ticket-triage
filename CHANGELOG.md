# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

The project is pre-1.0 and ships from `main`; no versioned release has been
tagged yet. This section records the initial feature set.

### Added

- `POST /reviews/retriage` sends tickets that fell back to `needs_human`
  during a provider outage (`provider_error` or `circuit_open`) back to the
  worker, so they no longer need a reviewer to label them by hand once the
  provider recovers. Parse failures still go to a reviewer.
- `GET /corrections/export?redact=true` replaces the sender and masks email
  addresses and phone-like numbers in the subject and body, so exported lines
  can go into the committed eval set without customer contact details. The
  README now warns that the plain export holds real customer text.

### Fixed

- Shutting down while the worker is mid-ticket no longer closes the provider
  client under it, which failed that ticket over to `needs_human`; the ticket
  is finished or, if the process exits first, retried once its claim expires.
- A malformed eval dataset or fixtures line (bad JSON, a missing field, an
  unknown gold label) or a malformed baseline exits 2 naming the file, instead
  of a traceback whose exit 1 reads as a regression. `--update-baseline`
  replaces a malformed baseline.
- `GET /tickets` and `GET /reviews/pending` order tickets that share a
  `created_at` by id, so paging through them no longer repeats or skips one.
- A provider usage count that is not a non-negative integer (a string, a
  bool) is recorded as unknown instead of breaking the cost math, which used
  to drop the call's `llm_calls` row and send the ticket to `needs_human`.
- The eval runner no longer writes a baseline or fixtures file from a run where a
  row hit a provider error, or a baseline from a `--limit` run; either one would
  lower the bar later runs are gated against.
- A ticket whose triage result keeps failing to save (a database error on the
  final write) is no longer re-run, with new provider calls, every
  `WORKER_CLAIM_TTL_SECONDS` forever. After `WORKER_MAX_CLAIM_ATTEMPTS` runs
  (default 3, `0` turns the cap off) the next claim moves it to `needs_human`
  with `triage_error = "attempts_exhausted"`, where reviewers see it.
  `POST /reviews/retriage` resets the count. Adds migration `0005`.
- Two `PUT /rules` requests that overlap on Postgres no longer fail with a
  `500` (duplicate rule position); the second waits for the first and the last
  one to commit wins.
- `GET /stats` computes provider-call totals and the p95 latency in SQL instead
  of loading every `llm_calls` row: 200,000 calls on Postgres 16 went from
  about 12.5 s to about 0.45 s, with the same figures.
- NUL characters no longer break writes on Postgres. They are dropped from
  ticket subjects and bodies, correction notes, edited replies, and model
  answers; an `external_id`, `message_id`, or `sender` containing one is a
  `422`. Before, the request failed with a `500`, and a model answer carrying
  one left its ticket claimed and re-triaged (and re-billed) every claim TTL.
- Two reviewers acting on the same ticket at once no longer both succeed.
  Approve and correct now check the ticket's status and write it in one
  conditional update, so the slower request gets `409 invalid_state` instead
  of overwriting an approval with a correction (or the reverse). Reply drafts
  get the same guard: an edit that races an approval can no longer change the
  text after a reviewer approved it, and approve/discard cannot overturn each
  other.
- Running more than one triage worker against the same database (several
  uvicorn processes or replicas) no longer classifies a ticket twice or lets
  one worker overwrite another's result. Workers now claim a ticket with a
  conditional update before calling the provider and only write while they
  hold the claim; abandoned claims are retaken after
  `WORKER_CLAIM_TTL_SECONDS` (default 300). Adds migration `0004`.
- `GET /corrections/export?since=...` no longer fails with a 500 on Postgres:
  the filter compared the naive parsed `since` with the aware timestamps that
  `timestamptz` columns return. `since` is now parsed to an aware UTC instant
  (a value without an offset is read as UTC) and applied in SQL for both the
  export and `GET /stats`, so it is also no longer shifted by a non-UTC
  Postgres session time zone.

### Changed

- The provider client honours `retry-after-ms` and `Retry-After` (seconds or
  HTTP date) on 429 and 5xx responses instead of retrying on its own fixed
  schedule, which spent retries on calls the provider had already said it
  would reject. A requested wait above `LLM_MAX_RETRY_AFTER_SECONDS`
  (default 30) fails the call immediately rather than stalling the worker.
- `GET /tickets` and `GET /reviews/pending` compute `total` with a SQL
  `COUNT` instead of loading every matching ticket, and fetch the triages for
  a page in one query instead of one query per ticket. The response shape is
  unchanged; at 20,000 tickets a 200-row page drops from about 340 ms to
  about 15 ms on SQLite.

### Added

- Ticket ingestion over REST (`POST /tickets`) and a generic email webhook
  (`POST /webhooks/email`), idempotent on the source `external_id`.
- LLM-based classification (intent, priority, sentiment, summary) through a
  strictly validated `TriageResult` schema, with one repair attempt and a
  `needs_human` fallback on repeated failure.
- A single background worker that polls for received tickets and triages them,
  using the database as the queue (no broker).
- A provider client with timeouts, bounded retries with backoff, and an
  in-memory circuit breaker; one `llm_calls` row recorded per call.
- First-match routing rules with read and transactional replace
  (`GET`/`PUT /rules`), seeded with defaults via migration.
- Review workflow: `GET /reviews/pending`, `POST /tickets/{id}/approve`,
  `POST /tickets/{id}/correct`, and gold-label export
  (`GET /corrections/export`) as JSONL in the eval-dataset shape.
- Operational stats (`GET /stats`) covering ticket-flow counts, provider spend,
  and per-queue and per-label breakdowns, with `?since=` filtering.
- Liveness (`GET /health`) and readiness (`GET /ready`) probes; readiness checks
  database connectivity and reports the circuit-breaker state.
- A committed, labeled eval dataset and an eval runner that measures
  classification accuracy against a stored baseline, runnable offline with
  recorded fixtures.
- SQLAlchemy models with CHECK constraints and hand-written Alembic migrations
  (SQLite in development, Postgres in production).
- Structured JSON logging with a request-id, a single `{"error": {"code",
  "message"}}` response shape, and an optional constant-time API-key gate.
