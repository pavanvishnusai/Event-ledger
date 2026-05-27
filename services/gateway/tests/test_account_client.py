from __future__ import annotations

import importlib
import importlib.util
import io
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest


def _clear_package(package_name: str) -> None:
    for module_name in list(sys.modules):
        if module_name == package_name or module_name.startswith(f"{package_name}."):
            del sys.modules[module_name]


def _load_gateway_modules(package_name: str) -> tuple[ModuleType, ModuleType]:
    service_root = Path(__file__).resolve().parents[1]
    app_dir = service_root / "app"
    init_file = app_dir / "__init__.py"
    if not init_file.exists():
        raise FileNotFoundError(f"Missing app package init file: {init_file}")

    _clear_package(package_name)
    spec = importlib.util.spec_from_file_location(
        package_name,
        init_file,
        submodule_search_locations=[str(app_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create import spec for package {package_name}")

    package_module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = package_module
    spec.loader.exec_module(package_module)

    account_client_module = importlib.import_module(f"{package_name}.account_client")
    logging_module = importlib.import_module(f"{package_name}.logging_config")
    return account_client_module, logging_module


def _build_client(account_client_module, *, max_retries: int = 2, backoff_base_seconds: float = 0.2, on_retry=None):
    return account_client_module.AccountServiceClient(
        account_client_module.AccountServiceClientConfig(
            base_url="http://account-service.test",
            timeout_seconds=1.0,
            max_retries=max_retries,
            backoff_base_seconds=backoff_base_seconds,
        ),
        on_retry=on_retry,
    )


class _DummyHttpResponse:
    def __init__(self, payload: str):
        self._payload = payload.encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _http_error(account_client_module, *, code: int, body: str = "{\"detail\":\"error\"}"):
    return account_client_module.error.HTTPError(
        url="http://account-service.test/accounts/acct-1/transactions",
        code=code,
        msg="error",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _apply(client) -> dict[str, object]:
    return client.apply_transaction(
        account_id="acct-1",
        event_id="evt-1",
        event_type="CREDIT",
        amount=Decimal("10.00"),
        currency="USD",
        event_timestamp="2026-05-15T14:02:11Z",
        metadata={"source": "pytest"},
    )


def test_retries_transient_http_503_then_succeeds(monkeypatch: pytest.MonkeyPatch):
    account_client_module, _ = _load_gateway_modules(f"gateway_client_test_{uuid4().hex}")

    attempt_count = 0
    retry_count = 0
    sleep_calls: list[float] = []

    def on_retry() -> None:
        nonlocal retry_count
        retry_count += 1

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    def fake_urlopen(req, timeout):
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count < 3:
            raise _http_error(account_client_module, code=503, body='{"detail":"temporarily unavailable"}')
        return _DummyHttpResponse(
            '{"accountId":"acct-1","eventId":"evt-1","applied":true,"duplicate":false,"balance":"10.00","currency":"USD"}'
        )

    client = _build_client(
        account_client_module,
        max_retries=2,
        backoff_base_seconds=0.2,
        on_retry=on_retry,
    )

    monkeypatch.setattr(account_client_module.urllib_request, "urlopen", fake_urlopen)
    monkeypatch.setattr(account_client_module.time, "sleep", fake_sleep)

    result = _apply(client)

    assert attempt_count == 3
    assert retry_count == 2
    assert sleep_calls == [0.2, 0.4]
    assert result["accountId"] == "acct-1"
    assert result["eventId"] == "evt-1"
    assert result["applied"] is True


def test_retries_timeout_errors_then_raises_unavailable(monkeypatch: pytest.MonkeyPatch):
    account_client_module, _ = _load_gateway_modules(f"gateway_client_test_{uuid4().hex}")

    attempt_count = 0
    sleep_calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    def fake_urlopen(req, timeout):
        nonlocal attempt_count
        attempt_count += 1
        raise account_client_module.error.URLError("timed out")

    client = _build_client(account_client_module, max_retries=2, backoff_base_seconds=0.1)

    monkeypatch.setattr(account_client_module.urllib_request, "urlopen", fake_urlopen)
    monkeypatch.setattr(account_client_module.time, "sleep", fake_sleep)

    with pytest.raises(account_client_module.AccountServiceUnavailableError) as exc_info:
        _apply(client)

    assert attempt_count == 3
    assert exc_info.value.attempts == 3
    assert "timed out" in exc_info.value.reason
    assert sleep_calls == [0.1, 0.2]


def test_non_retryable_422_is_not_retried(monkeypatch: pytest.MonkeyPatch):
    account_client_module, _ = _load_gateway_modules(f"gateway_client_test_{uuid4().hex}")

    attempt_count = 0
    sleep_calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    def fake_urlopen(req, timeout):
        nonlocal attempt_count
        attempt_count += 1
        raise _http_error(account_client_module, code=422, body='{"detail":"invalid payload"}')

    client = _build_client(account_client_module, max_retries=5, backoff_base_seconds=0.2)

    monkeypatch.setattr(account_client_module.urllib_request, "urlopen", fake_urlopen)
    monkeypatch.setattr(account_client_module.time, "sleep", fake_sleep)

    with pytest.raises(account_client_module.AccountServiceResponseError) as exc_info:
        _apply(client)

    assert attempt_count == 1
    assert exc_info.value.status_code == 422
    assert sleep_calls == []


def test_sends_trace_id_header_on_outbound_request(monkeypatch: pytest.MonkeyPatch):
    account_client_module, logging_module = _load_gateway_modules(f"gateway_client_test_{uuid4().hex}")

    captured_headers: dict[str, str] = {}

    def fake_urlopen(req, timeout):
        for key, value in req.header_items():
            captured_headers[key.lower()] = value
        return _DummyHttpResponse(
            '{"accountId":"acct-1","eventId":"evt-1","applied":true,"duplicate":false,"balance":"10.00","currency":"USD"}'
        )

    client = _build_client(account_client_module, max_retries=0, backoff_base_seconds=0.0)

    monkeypatch.setattr(account_client_module.urllib_request, "urlopen", fake_urlopen)

    token = logging_module.bind_trace_id("trace-client-123")
    try:
        _apply(client)
    finally:
        logging_module.reset_trace_id(token)

    assert captured_headers["x-trace-id"] == "trace-client-123"

