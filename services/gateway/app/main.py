import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, Response

from .account_client import (
    AccountServiceClient,
    AccountServiceClientConfig,
    AccountServiceResponseError,
    AccountServiceUnavailableError,
)
from .config import load_settings
from .idempotency import EventLockManager
from .logging_config import (
    TRACE_ID_HEADER,
    bind_request_context,
    bind_trace_id,
    configure_logging,
    get_trace_id,
    log_fields,
    reset_request_context,
    reset_trace_id,
)
from .metrics import InMemoryMetrics
from .models import EventCreateRequest, EventResponse, HealthResponse
from .storage import GatewayStorage

settings = load_settings()
configure_logging(settings.service_name)
logger = logging.getLogger("gateway")
storage = GatewayStorage(settings.db_path)
event_locks = EventLockManager()
metrics = InMemoryMetrics(
    service_name=settings.service_name,
    custom_keys=[
        "eventsAccepted",
        "duplicateEvents",
        "accountServiceFailures",
        "accountServiceRetries",
        "validationErrors",
    ],
)
account_client = AccountServiceClient(
    AccountServiceClientConfig(
        base_url=settings.account_service_url,
        timeout_seconds=settings.account_service_timeout_seconds,
        max_retries=settings.account_service_max_retries,
        backoff_base_seconds=settings.account_service_backoff_base_seconds,
    ),
    on_retry=lambda: metrics.increment_custom("accountServiceRetries"),
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    storage.init_db()
    logger.info("gateway_started")
    yield


app = FastAPI(title="Event Gateway API", lifespan=lifespan)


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
        if response.status_code == 422:
            metrics.increment_custom("validationErrors")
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


@app.get("/health", response_model=HealthResponse, response_model_by_alias=True)
def health() -> HealthResponse:
    db_ok = storage.check_connection()
    return HealthResponse(
        service=settings.service_name,
        status="ok" if db_ok else "degraded",
        database="ok" if db_ok else "unavailable",
        uptimeSeconds=metrics.uptime_seconds(),
        accountServiceUrl=settings.account_service_url,
    )


@app.get("/metrics")
def get_metrics() -> dict[str, object]:
    return metrics.snapshot()


def _to_utc_z(timestamp: datetime) -> str:
    return timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _get_stored_event_or_500(event_id: str) -> dict[str, object]:
    event = storage.get_event(event_id)
    if event is None:
        raise HTTPException(status_code=500, detail="Event persistence failed")
    return event


@app.post("/events", response_model=EventResponse, response_model_by_alias=True)
def create_event(payload: EventCreateRequest, response: Response) -> EventResponse:
    with event_locks.lock_for(payload.event_id):
        existing = storage.get_event(payload.event_id)
        if existing is not None:
            metrics.increment_custom("duplicateEvents")
            logger.info(
                "gateway_duplicate_event_detected",
                extra=log_fields(eventId=payload.event_id, accountId=payload.account_id),
            )
            existing["duplicate"] = True
            response.status_code = 200
            return EventResponse.model_validate(existing)

        event_timestamp_utc = _to_utc_z(payload.event_timestamp)

        try:
            account_result = account_client.apply_transaction(
                account_id=payload.account_id,
                event_id=payload.event_id,
                event_type=payload.event_type.value,
                amount=payload.amount,
                currency=payload.currency,
                event_timestamp=event_timestamp_utc,
                metadata=payload.metadata,
            )
        except AccountServiceUnavailableError as exc:
            metrics.increment_custom("accountServiceFailures")
            logger.error(
                "account_service_unavailable",
                extra=log_fields(
                    eventId=payload.event_id,
                    accountId=payload.account_id,
                    reason=exc.reason,
                    attempts=exc.attempts,
                ),
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "account_service_unavailable",
                    "message": "Event could not be applied because Account Service is unavailable",
                    "eventId": payload.event_id,
                    "traceId": get_trace_id(),
                },
            ) from exc
        except AccountServiceResponseError as exc:
            metrics.increment_custom("accountServiceFailures")
            logger.warning(
                "account_service_non_retryable_error",
                extra=log_fields(
                    eventId=payload.event_id,
                    accountId=payload.account_id,
                    statusCode=exc.status_code,
                    detail=exc.response_body,
                ),
            )
            raise HTTPException(status_code=502, detail="Account service returned an error") from exc

        created_at_utc = _to_utc_z(datetime.now(timezone.utc))
        account_duplicate = bool(account_result.get("duplicate", False))
        account_applied = bool(account_result.get("applied", not account_duplicate))
        account_balance = account_result.get("balance")
        account_balance_decimal = Decimal(str(account_balance)) if account_balance is not None else None

        inserted = storage.create_event_if_absent(
            event_id=payload.event_id,
            account_id=payload.account_id,
            event_type=payload.event_type.value,
            amount=payload.amount,
            currency=payload.currency,
            event_timestamp=event_timestamp_utc,
            metadata=payload.metadata,
            created_at=created_at_utc,
            account_applied=account_applied,
            account_duplicate=account_duplicate,
            account_balance=account_balance_decimal,
            account_response=account_result,
        )

        if not inserted:
            metrics.increment_custom("duplicateEvents")
            logger.info(
                "gateway_duplicate_event_detected",
                extra=log_fields(eventId=payload.event_id, accountId=payload.account_id),
            )
            existing = _get_stored_event_or_500(payload.event_id)
            existing["duplicate"] = True
            response.status_code = 200
            return EventResponse.model_validate(existing)

        logger.info(
            "gateway_new_event_stored",
            extra=log_fields(eventId=payload.event_id, accountId=payload.account_id),
        )
        metrics.increment_custom("eventsAccepted")

        stored = _get_stored_event_or_500(payload.event_id)
        stored["duplicate"] = False
        response.status_code = 201
        return EventResponse.model_validate(stored)


@app.get("/events/{event_id}", response_model=EventResponse, response_model_by_alias=True)
def get_event(event_id: str) -> EventResponse:
    event = storage.get_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return EventResponse.model_validate(event)


@app.get("/events", response_model=list[EventResponse], response_model_by_alias=True)
def list_events(account: str = Query(..., alias="account", min_length=1)) -> list[EventResponse]:
    events = storage.list_events_by_account(account)
    return [EventResponse.model_validate(event) for event in events]
