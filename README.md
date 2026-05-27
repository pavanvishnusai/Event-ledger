# Event Ledger

Event Ledger is a Python/FastAPI take-home project implemented as two independently runnable microservices with separate SQLite databases and synchronous REST communication.

## Architecture Overview

```text
Client
  |
  | POST /events
  v
Gateway Service (port 8000)
  - validates event payload
  - enforces event idempotency
  - stores accepted events
  - calls Account Service synchronously
  |
  | POST /accounts/{accountId}/transactions (X-Trace-Id propagated)
  v
Account Service (port 8001)
  - enforces transaction idempotency
  - stores transactions
  - computes account balance from ledger entries
```

Data separation:
- Gateway DB: `events` table only.
- Account Service DB: `transactions` table only.
- No shared DB and no shared in-process state.

## Services

### Event Gateway API
- Port: `8000`
- Own SQLite DB (`GATEWAY_DB_PATH`)
- Responsibilities:
  - ingest/validate events
  - idempotent event acceptance (`eventId` global uniqueness)
  - chronological event listing by account
  - synchronous apply call to Account Service
  - resiliency for downstream calls (timeout + bounded retry + exponential backoff)

### Account Service
- Port: `8001`
- Own SQLite DB (`ACCOUNT_DB_PATH`)
- Responsibilities:
  - idempotent transaction apply by `eventId`
  - account balance retrieval
  - account details with recent transactions

## Key Design Decisions

- Service separation:
  - Each service owns its own database and business boundary.
- Idempotency:
  - Gateway prevents duplicate event ingestion by `eventId`.
  - Account Service also enforces idempotency by `eventId` for defense-in-depth.
- Out-of-order event handling:
  - Gateway lists account events by `eventTimestamp` ascending, independent of arrival order.
- Balance computation:
  - Balance is computed as `sum(CREDIT) - sum(DEBIT)` from stored transactions.
- Trace propagation:
  - `X-Trace-Id` is accepted/generated/returned by both services.
  - Gateway forwards the same trace ID to Account Service.
- Resiliency pattern:
  - Gateway uses timeout + bounded retries + exponential backoff for transient downstream failures.
- Graceful degradation:
  - If Account Service remains unavailable, Gateway `POST /events` returns clear `503` and does not store a new event.
  - Gateway read endpoints still work from its own DB.
- Metrics:
  - Each service exposes in-memory `GET /metrics` with request counts, status counts, latency stats, and custom business counters.

## API Reference

### Gateway Endpoints
- `POST /events`
  - `201` on new accepted event
  - `200` on duplicate event (no downstream re-apply)
  - `503` when Account Service unavailable after retries
- `GET /events/{event_id}`
  - `200` if found, `404` if not found
- `GET /events?account={accountId}`
  - `200`, returns events ordered by `eventTimestamp` ascending
- `GET /health`
- `GET /metrics`

### Account Service Endpoints
- `POST /accounts/{account_id}/transactions`
  - `201` when transaction newly applied
  - `200` when duplicate ignored
- `GET /accounts/{account_id}/balance`
  - `200`, returns zero for unknown account
- `GET /accounts/{account_id}`
  - `200`, returns balance + recent transactions (descending by `eventTimestamp`)
- `GET /health`
- `GET /metrics`

## Running Locally

### Prerequisites
- Python `3.11+` (tested with `3.12` and `3.14`)
- `pip`

### Account Service

```bash
cd services/account_service
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload
```

### Gateway

```bash
cd services/gateway
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

## Running with Docker Compose

From repository root:

```bash
docker compose up --build
```

Endpoints:
- Gateway: `http://localhost:8000`
- Account Service: `http://localhost:8001`

Compose notes:
- Gateway uses `ACCOUNT_SERVICE_URL=http://account_service:8001` (service DNS name).
- Named volumes persist SQLite DB files:
  - `gateway_data`
  - `account_service_data`
- Healthchecks are configured for both containers.

## Running Tests

From repository root:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r services/gateway/requirements.txt -r services/account_service/requirements.txt
pytest -q
```

Optional subsets:

```bash
pytest -q services/account_service/tests
pytest -q services/gateway/tests
pytest -q tests/test_integration_flow.py
```

Current suite covers idempotency, validation, ordering, balance behavior, resiliency `503`, trace propagation, metrics shape/counters, and integration flow.

## Example Walkthrough

### 1) Start services

```bash
docker compose up --build
```

### 2) Submit CREDIT event

```bash
curl -i -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -d '{
    "eventId": "evt-001",
    "accountId": "acct-123",
    "type": "CREDIT",
    "amount": 150.00,
    "currency": "USD",
    "eventTimestamp": "2026-05-15T14:02:11Z",
    "metadata": {"source": "mainframe-batch", "batchId": "B-9042"}
  }'
```

Expected: `201 Created`.

### 3) Submit duplicate event

Run the same command again with `eventId: evt-001`.

Expected: `200 OK`, duplicate behavior, and no second downstream apply.

### 4) Submit out-of-order DEBIT (earlier timestamp)

```bash
curl -i -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -d '{
    "eventId": "evt-002",
    "accountId": "acct-123",
    "type": "DEBIT",
    "amount": 25.00,
    "currency": "USD",
    "eventTimestamp": "2026-05-15T13:59:59Z"
  }'
```

Expected: accepted and persisted; ordering is based on timestamp, not arrival time.

### 5) Get single event

```bash
curl -i http://localhost:8000/events/evt-001
```

### 6) List events chronologically

```bash
curl -i "http://localhost:8000/events?account=acct-123"
```

Expected: events ordered by `eventTimestamp` ascending.

### 7) Check account balance

```bash
curl -i http://localhost:8001/accounts/acct-123/balance
```

### 8) Check health

```bash
curl -i http://localhost:8000/health
curl -i http://localhost:8001/health
```

### 9) Check metrics

```bash
curl -i http://localhost:8000/metrics
curl -i http://localhost:8001/metrics
```

### 10) Verify trace propagation with custom trace id

```bash
curl -i -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -H "X-Trace-Id: demo-trace-123" \
  -d '{
    "eventId": "evt-trace-001",
    "accountId": "acct-123",
    "type": "CREDIT",
    "amount": 10.00,
    "currency": "USD",
    "eventTimestamp": "2026-05-15T14:10:00Z"
  }'
```

Expected:
- Response header includes `X-Trace-Id: demo-trace-123`.
- Gateway and Account Service logs include `"traceId":"demo-trace-123"`.

### 11) Simulate Account Service outage

If using Compose:

```bash
docker compose stop account_service
```

Then submit an event:

```bash
curl -i -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -d '{
    "eventId": "evt-down-001",
    "accountId": "acct-123",
    "type": "CREDIT",
    "amount": 5.00,
    "currency": "USD",
    "eventTimestamp": "2026-05-15T14:20:00Z"
  }'
```

Expected: `503 Service Unavailable` with `detail.error = "account_service_unavailable"`.

Gateway reads still work:

```bash
curl -i http://localhost:8000/events/evt-001
curl -i "http://localhost:8000/events?account=acct-123"
```

## Operational Notes

### Logs
- JSON logs from both services include `timestamp`, `level`, `service`, `traceId`, `method`, `path`, `statusCode`, `durationMs`, and operation-specific fields.

### Trace IDs
- Header name: `X-Trace-Id`.
- If missing, service generates a UUID.
- Gateway propagates trace ID to downstream Account Service calls.

### Metrics
- `GET /metrics` is in-memory and process-local.
- Metrics reset on service restart.
- Gateway custom counters:
  - `eventsAccepted`
  - `duplicateEvents`
  - `accountServiceFailures`
  - `accountServiceRetries`
  - `validationErrors`
- Account Service custom counters:
  - `transactionsApplied`
  - `duplicateTransactions`
  - `balanceRequests`

### Health checks
- `GET /health` returns local service status quickly.
- Includes DB connectivity status and uptime.
- Gateway health also reports configured `accountServiceUrl`; it does not block on live downstream ping.

### Config env vars

Gateway:
- `ACCOUNT_SERVICE_URL` (default: `http://localhost:8001`)
- `ACCOUNT_SERVICE_TIMEOUT_SECONDS` (default: `2`)
- `ACCOUNT_SERVICE_MAX_RETRIES` (default: `2`)
- `ACCOUNT_SERVICE_BACKOFF_BASE_SECONDS` (default: `0.2`)
- `GATEWAY_DB_PATH` (default: `services/gateway/gateway.db`)

Account Service:
- `ACCOUNT_DB_PATH` (default: `services/account_service/account_service.db`)

## Known Limitations / Future Improvements

- Metrics are in-memory only and reset on restart.
- No OpenTelemetry backend export (only trace ID propagation + structured logs).
- No async reconciliation queue/outbox for downstream failures.
- No authentication/authorization.
- SQLite is used for simplicity; no production-grade DB, migrations, or HA setup yet.
- No circuit breaker implementation (current resiliency is timeout + bounded retry + backoff).
- Duplicate-event concurrency guard is in-process; multi-replica deployments would need distributed coordination.

## Suggested Commit Sequence

1. Scaffold monorepo and service skeletons.
2. Implement core ledger behavior and idempotency.
3. Add trace propagation and structured JSON logging.
4. Add resiliency (timeout + bounded retry + backoff) and graceful degradation.
5. Add automated tests (unit/service/integration).
6. Add metrics, health diagnostics, and final operational documentation.
