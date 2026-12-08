# Resilient Webhook Processor

A small backend service that receives webhooks and handles the three ways
webhooks routinely go wrong in production:

1. **Spoofing.** Anyone who can find your endpoint URL can POST to it.
   Without verification, you'd process fake events from strangers.
2. **Duplicate delivery.** Webhook senders (Stripe, GitHub, etc.) promise
   "at least once" delivery, not "exactly once." Timeouts, retries on the
   sender's side, or load balancer quirks mean the same event can arrive
   two or more times. Processing it twice can double-charge a customer,
   ship two boxes, or send two emails.
3. **Transient downstream failures.** The thing you call *after* receiving
   a webhook (your DB, another API, a queue) can fail temporarily. Giving
   up immediately loses data; retrying forever on something that will
   never succeed (like a malformed request) wastes time and resources.

This project handles all three: HMAC signature verification, DB-enforced
idempotency, and retry with exponential backoff — all with structured logs
so you can see exactly what happened to any given event.

## Architecture

```
                    POST /webhook
                          │
                          ▼
              ┌───────────────────────┐
              │ 1. Read RAW body bytes│   <- must happen before any parsing,
              └───────────┬───────────┘      signature was computed over raw bytes
                          │
                          ▼
              ┌───────────────────────┐
              │ 2. Verify HMAC-SHA256 │
              │    signature          │
              └───────────┬───────────┘
                          │
                 invalid  │  valid
              ┌───────────┴───────────┐
              ▼                       ▼
         401 Unauthorized   ┌───────────────────────┐
         (log + return)     │ 3. Parse JSON,        │
                            │    derive idempotency │
                            │    key                │
                            └───────────┬───────────┘
                                        │
                                        ▼
                             ┌───────────────────────┐
                             │ 4. Claim event        │
                             │    (INSERT, unique    │
                             │    constraint on DB)  │
                             └───────────┬───────────┘
                                         │
                             duplicate   │   new
                         ┌───────────────┴───────────────┐
                         ▼                               ▼
                200 already_processed        ┌───────────────────────┐
                (log + return, no further    │ 5. process_event()    │
                 processing)                 │    wrapped in         │
                                             │    retry_with_backoff │
                                             └───────────┬───────────┘
                                                         │
                                       exhausted retries │ succeeded
                                    or PermanentError    │
                                ┌────────────────────────┴──────┐
                                ▼                               ▼
                     mark_failed() in DB               mark_completed() in DB
                     log outcome                       log outcome
                     500 Internal Server Error          200 completed
```

Every step logs a structured JSON line tagged with the event's
`idempotency_key`, so you can grep/filter one event's full lifecycle across
signature check → dedup check → processing → outcome.

## Project structure

```
resilient-webhook-processor/
├── app.py            # Flask endpoint — wires all pieces together
├── verify.py          # HMAC-SHA256 signature verification
├── dedup.py             # Idempotency / deduplication (DB-enforced)
├── retry.py               # Exponential backoff retry wrapper
├── logger.py                # Structured JSON logging
├── db.py                       # DB connection (Postgres + SQLite)
├── schema.sql                    # processed_events table (Postgres)
├── requirements.txt
├── README.md
└── tests/
    ├── test_verify.py
    ├── test_dedup.py
    ├── test_retry.py
    └── test_endpoint.py            # end-to-end tests
```

## How each piece works

- **`verify.py`** — hashes the *raw* request body (never a re-parsed/
  re-serialized JSON object, which can hash differently than the original
  bytes even when semantically identical) and compares digests with
  `hmac.compare_digest()` instead of `==`, to avoid timing attacks.
- **`dedup.py`** — a `processed_events` table with a `UNIQUE` constraint on
  `idempotency_key`. Claiming an event is a single `INSERT`; if it violates
  the unique constraint, the DB itself tells us it's a duplicate — no
  race condition, even under concurrent duplicate deliveries.
- **`retry.py`** — retries `TransientError`s with
  `delay = min(base_delay * 2**attempt, max_delay) + jitter`, but lets
  `PermanentError`s through immediately without wasting a retry budget on
  something that can't succeed.
- **`logger.py`** — one JSON object per log line (`timestamp`,
  `idempotency_key`, `stage`, `status`, plus extras like `attempt` or
  `latency_ms`). Never logs the webhook secret or raw signature.
- **`db.py`** — a small wrapper so the rest of the code writes plain SQL
  with `?` placeholders and doesn't need to know whether it's talking to
  Postgres or SQLite.

## Setup

Requires Python 3.11+.

```bash
cd resilient-webhook-processor
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements-dev.txt   # app + pytest
```

### Option A — SQLite (no install required, good for local dev)

This is the default. Just run it:

```bash
export WEBHOOK_SECRET="dev-secret-change-me"
python3 app.py
```

A `webhook_processor.db` SQLite file is created automatically in the
project directory on first run.

### Option B — PostgreSQL

```bash
export DATABASE_URL="postgresql://user:password@localhost:5432/webhook_processor"
export WEBHOOK_SECRET="dev-secret-change-me"
python3 app.py
```

The `processed_events` table (from `schema.sql`) is created automatically
on startup if it doesn't already exist.

### Configuration (environment variables)

| Variable             | Default                          | Purpose                                  |
|----------------------|-----------------------------------|-------------------------------------------|
| `WEBHOOK_SECRET`      | `dev-secret-change-me` (required on Vercel) | Shared HMAC secret             |
| `DATABASE_URL`        | `sqlite:///webhook_processor.db` | `sqlite:///...` or `postgresql://...`     |
| `RETRY_MAX_ATTEMPTS`  | `5`                               | Max attempts before marking failed        |
| `RETRY_BASE_DELAY`    | `1.0`                             | Base delay (seconds) for backoff          |
| `RETRY_MAX_DELAY`     | `60.0`                            | Cap on backoff delay (seconds)            |
| `PORT`                | `5000`                            | Port the server listens on                |

## Running it locally + sending a test webhook

Start the server:

```bash
export WEBHOOK_SECRET="dev-secret-change-me"
python3 app.py
```

In another terminal, compute a valid HMAC signature with `openssl` and send
a webhook with `curl`:

```bash
SECRET="dev-secret-change-me"
BODY='{"event_id": "evt_1001", "customer": "acme_corp", "amount": 4200}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')

curl -X POST http://localhost:5000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature-256: sha256=$SIG" \
  -d "$BODY"
# -> {"status":"completed"}
```

Send the exact same request again to see deduplication kick in:

```bash
curl -X POST http://localhost:5000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature-256: sha256=$SIG" \
  -d "$BODY"
# -> {"status":"already_processed"}
```

Send a tampered body with the *original* signature to see it rejected:

```bash
curl -i -X POST http://localhost:5000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature-256: sha256=$SIG" \
  -d '{"event_id": "evt_1001", "customer": "acme_corp", "amount": 999999}'
# -> HTTP/1.1 401 UNAUTHORIZED
```

Trigger the retry path (the stub `process_event` recognizes a `simulate`
field so you can test this without a real flaky downstream):

```bash
TBODY='{"event_id": "evt_transient_demo", "simulate": "transient_failure"}'
TSIG=$(printf '%s' "$TBODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')

curl -X POST http://localhost:5000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature-256: sha256=$TSIG" \
  -d "$TBODY"
# -> takes ~15s (5 attempts, exponential backoff), then {"status":"failed",...}
```

Watch the server's stdout while that request runs — you'll see one JSON log
line per retry attempt with an increasing `delay_seconds`.

And a permanent failure, which fails on the first attempt with no retries:

```bash
PBODY='{"event_id": "evt_permanent_demo", "simulate": "permanent_failure"}'
PSIG=$(printf '%s' "$PBODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')

curl -X POST http://localhost:5000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature-256: sha256=$PSIG" \
  -d "$PBODY"
# -> fails in milliseconds, {"status":"failed",...}
```

## Running the tests

```bash
python3 -m pytest tests/ -v
```

Tests use a fresh temporary SQLite file per test (no Postgres required) and
override `RETRY_MAX_ATTEMPTS` / `RETRY_BASE_DELAY` to small values so the
retry/backoff tests run in well under a second while still exercising the
real backoff logic. Covered:

- Duplicate payload + valid signature sent twice → processed only once
- Tampered payload with original signature → rejected with 401
- Missing / malformed signature header → rejected with 401
- Simulated downstream failure → retries happen with increasing delay,
  eventually gives up after `max_attempts`
- Simulated permanent error → does not retry, fails immediately
- Full end-to-end happy path → 200 with the expected log trace

## Deploying to Vercel

Vercel runs `app.py` as a Flask function with no extra setup
(`vercel.json` only sets the timeout and keeps tests out of the bundle).

1. **Database.** Function files are read-only and `/tmp` is wiped between
   cold starts, so dedup needs Postgres. In the Vercel project, open
   **Storage → Create Database → Neon** (free plan, no card). It sets `DATABASE_URL`;
   the table is created on the first request. Without it the app falls back
   to SQLite in `/tmp`, which only dedups within one warm instance.
2. **Secret.** Add `WEBHOOK_SECRET` under **Settings → Environment
   Variables** (e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`).
   The deployment refuses to start without it.
3. **Deploy.** Either `npx vercel` from this folder (then `npx vercel --prod`),
   or push the folder to GitHub and import it at vercel.com/new.
4. Check it: `GET https://<project>.vercel.app/health`, then send the signed
   `curl` from above to `https://<project>.vercel.app/webhook`.

If the database drops an idle connection, the next request fails with a 500
(which webhook senders retry) and the one after reconnects.

## Limitations / What I'd add next

- **Retries block the request.** Right now a flaky downstream call means
  the HTTP request to `/webhook` stays open for the full retry duration
  (up to ~30s+ with default settings). In production I'd `202 Accept`
  immediately, push the event onto a queue (SQS/Redis/Celery), and do the
  retrying in a background worker so the sender's connection isn't held
  open and doesn't time out.
- **No dead-letter table.** Events that exhaust all retries are marked
  `failed` in `processed_events` but there's no separate queue or table
  for manual inspection/replay. I'd add a `dead_letter_events` table (or a
  dedicated queue) with the full payload and error history, plus an admin
  endpoint to reprocess them deliberately.
- **No rate limiting.** The endpoint will accept and attempt to process
  requests as fast as they arrive. A misbehaving sender (or an attacker
  with a valid-looking payload but no real signature, hammering the
  endpoint) could add load. I'd add per-source rate limiting at the
  reverse proxy or with something like `Flask-Limiter`.
- **Single autocommit transaction per statement.** `db.py` uses Postgres
  autocommit mode for simplicity. Claiming an event and later marking it
  completed/failed are two separate statements/transactions, not one
  atomic unit — acceptable here since the unique constraint alone
  prevents double-processing, but a system with more invariants to
  maintain would want explicit transaction boundaries.
- **No webhook replay / signature timestamp window.** Many providers
  (Stripe, GitHub) include a timestamp in the signed payload and reject
  requests outside a tolerance window, to limit how long a captured
  request stays "valid" if replayed. This implementation doesn't enforce
  that; I'd add it if the sender's signing scheme includes a timestamp.
- **No structured metrics/alerting.** Logs are structured JSON, but
  there's no metrics endpoint (Prometheus-style) for things like
  retry rate, failure rate, or p99 processing latency — useful once this
  is running somewhere you actually watch dashboards for.
