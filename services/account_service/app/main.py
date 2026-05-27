import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Path, Request, Response

from .config import load_settings
from .logging_config import (
    TRACE_ID_HEADER,
    bind_request_context,
    bind_trace_id,
    configure_logging,
    log_fields,
    reset_request_context,
    reset_trace_id,
)
from .metrics import InMemoryMetrics
from .models import (
    AccountResponse,
    BalanceResponse,
    HealthResponse,
    TransactionApplyResponse,
    TransactionCreateRequest,
)
from .storage import AccountStorage

settings = load_settings()
configure_logging(settings.service_name)
logger = logging.getLogger("account_service")
storage = AccountStorage(settings.db_path)
metrics = InMemoryMetrics(
    service_name=settings.service_name,
    custom_keys=["transactionsApplied", "duplicateTransactions", "balanceRequests"],
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    storage.init_db()
    logger.info("account_service_started")
    yield


app = FastAPI(title="Account Service", lifespan=lifespan)


def _resolve_endpoint(request: Request) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str):
        return route_path
    return request.url.path


@app.middleware("http")
async def trace_and_logging_middleware(request: Request, call_next):
    incoming_trace_id = request.headers.get(TRACE_ID_HEADER, "").strip()
    trace_id = incoming_trace_id or str(uuid4())
    request.state.trace_id = trace_id

    trace_token = bind_trace_id(trace_id)
    request_tokens = bind_request_context(request.method, request.url.path)
    started_at = perf_counter()

    try:
        response = await call_next(request)
        duration_ms = round((perf_counter() - started_at) * 1000, 3)
        response.headers[TRACE_ID_HEADER] = trace_id
        metrics.record_request(
            method=request.method,
            endpoint=_resolve_endpoint(request),
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        logger.info(
            "request_completed",
            extra=log_fields(statusCode=response.status_code, durationMs=duration_ms),
        )
        return response
    except Exception as exc:
        duration_ms = round((perf_counter() - started_at) * 1000, 3)
        status_code = getattr(exc, "status_code", 500)
        metrics.record_request(
            method=request.method,
            endpoint=_resolve_endpoint(request),
            status_code=status_code,
            duration_ms=duration_ms,
        )
        logger.exception(
            "request_failed",
            extra=log_fields(statusCode=status_code, durationMs=duration_ms),
        )
        raise
    finally:
        reset_request_context(request_tokens)
        reset_trace_id(trace_token)


def _to_utc_z(timestamp: datetime) -> str:
    return timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@app.get("/health", response_model=HealthResponse, response_model_by_alias=True)
def health() -> HealthResponse:
    db_ok = storage.check_connection()
    return HealthResponse(
        service=settings.service_name,
        status="ok" if db_ok else "degraded",
        database="ok" if db_ok else "unavailable",
        uptimeSeconds=metrics.uptime_seconds(),
    )


@app.get("/metrics")
def get_metrics() -> dict[str, object]:
    return metrics.snapshot()


@app.post(
    "/accounts/{account_id}/transactions",
    response_model=TransactionApplyResponse,
    response_model_by_alias=True,
)
def create_transaction(
    payload: TransactionCreateRequest,
    response: Response,
    account_id: str = Path(..., min_length=1),
) -> TransactionApplyResponse:
    result = storage.apply_transaction_if_absent(
        account_id=account_id,
        event_id=payload.event_id,
        event_type=payload.event_type.value,
        amount=payload.amount,
        currency=payload.currency,
        event_timestamp=_to_utc_z(payload.event_timestamp),
        metadata=payload.metadata,
        created_at=_to_utc_z(datetime.now(timezone.utc)),
    )

    is_applied = bool(result["applied"])
    response.status_code = 201 if is_applied else 200

    if is_applied:
        metrics.increment_custom("transactionsApplied")
        logger.info(
            "account_transaction_applied",
            extra=log_fields(eventId=payload.event_id, accountId=account_id),
        )
    else:
        metrics.increment_custom("duplicateTransactions")
        logger.info(
            "account_duplicate_transaction_ignored",
            extra=log_fields(eventId=payload.event_id, accountId=account_id),
        )

    return TransactionApplyResponse.model_validate(result)


@app.get("/accounts/{account_id}/balance", response_model=BalanceResponse, response_model_by_alias=True)
def get_balance(account_id: str = Path(..., min_length=1)) -> BalanceResponse:
    balance = storage.get_balance(account_id)
    metrics.increment_custom("balanceRequests")
    logger.info(
        "account_balance_requested",
        extra=log_fields(accountId=account_id, balance=str(balance["balance"])),
    )
    return BalanceResponse.model_validate(balance)


@app.get("/accounts/{account_id}", response_model=AccountResponse, response_model_by_alias=True)
def get_account(account_id: str = Path(..., min_length=1)) -> AccountResponse:
    account = storage.get_account_details(account_id)
    return AccountResponse.model_validate(account)
