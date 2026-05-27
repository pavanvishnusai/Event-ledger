import json
import logging
import socket
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable
from urllib import error, request as urllib_request

from .logging_config import TRACE_ID_HEADER, get_trace_id, log_fields

RETRYABLE_HTTP_STATUS_CODES = {429, 502, 503, 504}


@dataclass(frozen=True)
class AccountServiceClientConfig:
    base_url: str
    timeout_seconds: float
    max_retries: int
    backoff_base_seconds: float


class AccountServiceUnavailableError(Exception):
    def __init__(self, message: str, *, reason: str, attempts: int):
        super().__init__(message)
        self.reason = reason
        self.attempts = attempts


class AccountServiceResponseError(Exception):
    def __init__(self, message: str, *, status_code: int, response_body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class AccountServiceClient:
    def __init__(
        self,
        config: AccountServiceClientConfig,
        *,
        on_retry: Callable[[], None] | None = None,
    ):
        self.config = config
        self.logger = logging.getLogger("gateway.account_client")
        self._on_retry = on_retry

    def apply_transaction(
        self,
        *,
        account_id: str,
        event_id: str,
        event_type: str,
        amount: Decimal,
        currency: str,
        event_timestamp: str,
        metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        payload = {
            "eventId": event_id,
            "type": event_type,
            "amount": str(amount),
            "currency": currency,
            "eventTimestamp": event_timestamp,
            "metadata": metadata,
        }
        body = json.dumps(payload).encode("utf-8")

        total_attempts = 1 + max(0, self.config.max_retries)

        for attempt in range(1, total_attempts + 1):
            self.logger.info(
                "account_service_call_attempt",
                extra=log_fields(
                    eventId=event_id,
                    accountId=account_id,
                    attempt=attempt,
                    maxAttempts=total_attempts,
                    timeoutSeconds=self.config.timeout_seconds,
                ),
            )

            req = urllib_request.Request(
                url=f"{self.config.base_url}/accounts/{account_id}/transactions",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    TRACE_ID_HEADER: get_trace_id(),
                },
                method="POST",
            )

            try:
                with urllib_request.urlopen(req, timeout=self.config.timeout_seconds) as response:
                    raw = response.read().decode("utf-8")

                if not raw:
                    reason = "empty_response"
                    if attempt < total_attempts:
                        self._log_retry(
                            event_id=event_id,
                            account_id=account_id,
                            attempt=attempt,
                            total_attempts=total_attempts,
                            reason=reason,
                        )
                        self._sleep_before_retry(attempt)
                        continue
                    self.logger.error(
                        "account_service_unavailable",
                        extra=log_fields(
                            eventId=event_id,
                            accountId=account_id,
                            attempts=attempt,
                            reason=reason,
                        ),
                    )
                    raise AccountServiceUnavailableError(
                        "Account service is unavailable",
                        reason=reason,
                        attempts=attempt,
                    )

                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    reason = "invalid_json_response"
                    if attempt < total_attempts:
                        self._log_retry(
                            event_id=event_id,
                            account_id=account_id,
                            attempt=attempt,
                            total_attempts=total_attempts,
                            reason=reason,
                        )
                        self._sleep_before_retry(attempt)
                        continue
                    self.logger.error(
                        "account_service_unavailable",
                        extra=log_fields(
                            eventId=event_id,
                            accountId=account_id,
                            attempts=attempt,
                            reason=reason,
                        ),
                    )
                    raise AccountServiceUnavailableError(
                        "Account service is unavailable",
                        reason=reason,
                        attempts=attempt,
                    ) from exc

                self.logger.info(
                    "account_service_call_success",
                    extra=log_fields(
                        eventId=event_id,
                        accountId=account_id,
                        attempt=attempt,
                        statusCode=200,
                    ),
                )
                return parsed
            except error.HTTPError as exc:
                body_text = exc.read().decode("utf-8")
                is_retryable = exc.code in RETRYABLE_HTTP_STATUS_CODES
                if is_retryable and attempt < total_attempts:
                    self._log_retry(
                        event_id=event_id,
                        account_id=account_id,
                        attempt=attempt,
                        total_attempts=total_attempts,
                        reason=f"http_{exc.code}",
                    )
                    self._sleep_before_retry(attempt)
                    continue

                if is_retryable:
                    self.logger.error(
                        "account_service_unavailable",
                        extra=log_fields(
                            eventId=event_id,
                            accountId=account_id,
                            attempts=attempt,
                            reason=f"http_{exc.code}",
                            statusCode=exc.code,
                        ),
                    )
                    raise AccountServiceUnavailableError(
                        "Account service is unavailable",
                        reason=f"http_{exc.code}",
                        attempts=attempt,
                    ) from exc

                raise AccountServiceResponseError(
                    "Account service returned a non-retryable HTTP error",
                    status_code=exc.code,
                    response_body=body_text,
                ) from exc
            except (error.URLError, socket.timeout, TimeoutError) as exc:
                reason = _exception_reason(exc)
                if attempt < total_attempts:
                    self._log_retry(
                        event_id=event_id,
                        account_id=account_id,
                        attempt=attempt,
                        total_attempts=total_attempts,
                        reason=reason,
                    )
                    self._sleep_before_retry(attempt)
                    continue

                self.logger.error(
                    "account_service_unavailable",
                    extra=log_fields(
                        eventId=event_id,
                        accountId=account_id,
                        attempts=attempt,
                        reason=reason,
                    ),
                )
                raise AccountServiceUnavailableError(
                    "Account service is unavailable",
                    reason=reason,
                    attempts=attempt,
                ) from exc

        self.logger.error(
            "account_service_unavailable",
            extra=log_fields(
                eventId=event_id,
                accountId=account_id,
                attempts=total_attempts,
                reason="retry_exhausted",
            ),
        )
        raise AccountServiceUnavailableError(
            "Account service is unavailable",
            reason="retry_exhausted",
            attempts=total_attempts,
        )

    def _sleep_before_retry(self, attempt: int) -> None:
        delay = self.config.backoff_base_seconds * (2 ** (attempt - 1))
        if delay > 0:
            time.sleep(delay)

    def _log_retry(self, *, event_id: str, account_id: str, attempt: int, total_attempts: int, reason: str) -> None:
        next_attempt = attempt + 1
        backoff_seconds = self.config.backoff_base_seconds * (2 ** (attempt - 1))
        if self._on_retry is not None:
            self._on_retry()
        self.logger.warning(
            "account_service_call_retry",
            extra=log_fields(
                eventId=event_id,
                accountId=account_id,
                attempt=attempt,
                nextAttempt=next_attempt,
                maxAttempts=total_attempts,
                reason=reason,
                backoffSeconds=round(backoff_seconds, 3),
            ),
        )


def _exception_reason(exc: Exception) -> str:
    if isinstance(exc, error.URLError):
        return str(getattr(exc, "reason", exc))
    return str(exc)
