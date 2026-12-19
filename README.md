# Marigold Valley Gravity — Idempotent Ingest & Merge Service

A typed FastAPI + SQLite (WAL) service that idempotently ingests paginated member exports and claims, merges duplicate member identities by UTC event time, enforces monotone opt-out and deceased rules, and serves a prioritised care-gap outreach worklist.

## Run Steps

### Local (Python 3.11+)
```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```
On startup, if the database has no ingest runs, the service automatically seeds `data/members_page_1..3.json` and `data/recent_claims.json` into tenant `marigold-valley`.

### Run Tests
```bash
python -m pytest -v
```

### Docker
```bash
docker build -t marigold-gravity .
docker run -p 8000:8000 marigold-gravity
```

## Key Endpoints

- `GET /healthz` / `GET /readyz` — liveness and readiness probes
- `POST /v1/ingest/members` — idempotent member page ingest (`X-Tenant-Id`, optional `Idempotency-Key`)
- `POST /v1/ingest/claims` — idempotent claims ingest
- `GET /v1/worklist?care_manager=Alvarez+R.&gap=COL-E` — **prioritised care manager worklist** (excludes `do_not_contact`, `deceased_date`, and zero-gap members)
- `GET /v1/golden-members?care_manager=...&gap=...` — paginated search across golden records
- `GET /v1/golden-members/{golden_id}` — lookup by opaque `golden_id`
- `POST /v1/golden-members/lookup` — lookup by `{"member_id": "SYN-M-..."}` in body (keeps member IDs out of URLs and access logs)
- `GET /admin` & `GET /admin/status` — minimal HTML/JSON ingest & dead-letter status view
- `GET /metrics` — Prometheus text metrics

## Stack Choices

- **Framework:** FastAPI + Pydantic v2 for strict request/row validation, OpenAPI docs, and fast typed development.
- **Persistence:** SQLite in WAL mode for zero-infrastructure single-container deployment and ACID merges; schema is standard SQL and tenant-scoped (`tenant_id` on every table/index) for straightforward migration to PostgreSQL.
- **Auth / Tenanting:** Tenant isolation via `X-Tenant-Id` header (defaults to `marigold-valley` for local/demo ergonomics). Production would extract `tenant_id` from a verified JWT/Bearer token.

## Assumptions

- **Claims gap closure:** Informational codes (`FLU`, `AWV`) are stored idempotently without altering `COL-E`/`BCS-E` gaps. Claims with `code` in `{"COL-E", "BCS-E"}` close the corresponding gap on the linked golden record.
- **Event-time tie-breaker:** When two records for the same person share the exact same UTC `last_contact_at` (or both are `null`), the lexicographically higher `member_id` wins scalar fields, while `open_gaps` is the union across linked records and `do_not_contact` / `deceased_date` are monotone (`True` / non-null always wins).
- **Priority score:** Combines `risk_tier * 100`, `len(open_gaps) * 40`, outreach outcome adjustment (`None: +25`, `no_answer: +15`, `voicemail: +10`, `reached: -15`, `wrong_number: -25`), and staleness (`+60` if never contacted, else `min(days_since, 120) * 0.5`).

## Data Issues Found & Handled

1. **Duplicate people with nickname variants & mixed timezones:** Three pairs (`Bob`/`Robert Villarreal`, `Liz`/`Elizabeth Underhill`, `Francisco`/`Paco Underhill`) appear under distinct `member_id`s with identical UTC instants written in `-05:00`, `-06:00`, and `Z`. Handled by normalizing all timestamps to UTC, canonicalizing nicknames + `last_name` + `birth_year` into `identity_key`, and recomputing the golden record deterministically (115 raw -> 112 golden).
2. **Phone pool collisions:** Synthetic `(414) 555-01xx` numbers are shared across unrelated members, so phone is excluded from the match key to prevent false merges.
3. **Conflicting `contact_prefs`:** Several `do_not_contact: true` records also have `phone: true` or `sms: true`. Handled by enforcing `contactable = (not do_not_contact) and (deceased_date is None)` and forcing `pref_phone`/`pref_sms` to `false` when not contactable.
4. **Null `last_contact_at` (18 records) & synthetic sex/gap mismatches:** Null timestamps sort below any timestamped event and receive a high-priority boost for initial outreach; `sex` is excluded from `identity_key` so cross-coded synthetic records still merge safely.

## What Was Cut

- No JWT/RBAC middleware (replaced by `X-Tenant-Id` header for reviewer/demo access).
- No background worker queue in this single-container slice (ingest runs synchronously per page).
- No fuzzy edit-distance matching beyond the curated nickname dictionary, keeping false-merge risk near zero.

## Scaling Note (5M Records per Tenant)

To scale from 115 rows to ~5M records per tenant (~50M+ total), ingest must decouple HTTP acceptance from merge computation. `POST /v1/ingest/*` would validate headers, compute the batch `payload_hash`, persist raw pages to object storage, and enqueue a `(tenant_id, run_id, page_uri)` job onto a partitioned queue (e.g., SQS or Kafka partitioned by `tenant_id`).

Workers would pull batches with bounded concurrency and apply **backpressure**: when queue depth or DB write latency crosses a threshold, workers slow prefetching and the ingest API returns `429 Too Many Requests` with `Retry-After` rather than exhausting memory or connections. Within each worker, records are deduplicated by `idempotency_key` before acquiring a short per-`(tenant_id, identity_key)` advisory lock or upsert to recompute the golden row.

**What SQLite gives up:** SQLite allows only one writer at a time, lacks network-attached horizontal read replicas, and degrades on concurrent multi-worker writes at 5M-row scale. Migrating the same tenant-scoped schema to **PostgreSQL** (partitioned by `tenant_id`, with a partial covering index on `(tenant_id, care_manager, priority_score DESC) WHERE contactable = true`) preserves sub-200ms p95 worklist queries while supporting concurrent ingest workers and connection pooling (PgBouncer).
