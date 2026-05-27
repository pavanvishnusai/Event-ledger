from __future__ import annotations

import importlib
import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient


def _clear_package(package_name: str) -> None:
    for module_name in list(sys.modules):
        if module_name == package_name or module_name.startswith(f"{package_name}."):
            del sys.modules[module_name]


def load_service_main(service_root: Path, package_name: str) -> ModuleType:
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

    return importlib.import_module(f"{package_name}.main")


class FakeAccountClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.delay_seconds = 0.0
        self._lock = threading.Lock()

    def apply_transaction(self, **kwargs: Any) -> dict[str, Any]:
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        with self._lock:
            self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {
            "accountId": kwargs["account_id"],
            "eventId": kwargs["event_id"],
            "applied": True,
            "duplicate": False,
            "balance": "100.00",
            "currency": kwargs["currency"],
        }


def _event_payload(
    *,
    event_id: str,
    account_id: str,
    event_type: str,
    amount: str,
    timestamp: str,
) -> dict[str, object]:
    return {
        "eventId": event_id,
        "accountId": account_id,
        "type": event_type,
        "amount": amount,
        "currency": "USD",
        "eventTimestamp": timestamp,
        "metadata": {"source": "pytest"},
    }


@pytest.fixture
def gateway_service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    service_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "gateway_test.db"

    monkeypatch.setenv("GATEWAY_DB_PATH", str(db_path))
    monkeypatch.setenv("ACCOUNT_SERVICE_MAX_RETRIES", "0")
    monkeypatch.setenv("ACCOUNT_SERVICE_BACKOFF_BASE_SECONDS", "0")

    module = load_service_main(service_root, f"gateway_test_{uuid4().hex}")
    module.storage = module.GatewayStorage(db_path)
    module.storage.init_db()

    fake_client = FakeAccountClient()
    module.account_client = fake_client

    with TestClient(module.app) as client:
        yield {"client": client, "module": module, "fake_client": fake_client}


def test_post_events_success_returns_201_and_stores_event(gateway_service):
    client = gateway_service["client"]
    fake_client = gateway_service["fake_client"]

    response = client.post(
        "/events",
        json=_event_payload(
            event_id="evt-gw-1",
            account_id="acct-gw-1",
            event_type="CREDIT",
            amount="150.00",
            timestamp="2026-05-15T14:02:11Z",
        ),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["eventId"] == "evt-gw-1"
    assert body["duplicate"] is False
    assert body["applied"] is True
    assert len(fake_client.calls) == 1

    stored = client.get("/events/evt-gw-1")
    assert stored.status_code == 200
    assert stored.json()["eventId"] == "evt-gw-1"


def test_duplicate_post_returns_200_and_does_not_call_account_service_twice(gateway_service):
    client = gateway_service["client"]
    fake_client = gateway_service["fake_client"]

    payload = _event_payload(
        event_id="evt-gw-dup",
        account_id="acct-gw-dup",
        event_type="CREDIT",
        amount="10.00",
        timestamp="2026-05-15T14:02:11Z",
    )

    first = client.post("/events", json=payload)
    second = client.post("/events", json=payload)

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert len(fake_client.calls) == 1


def test_list_events_is_sorted_by_event_timestamp_ascending(gateway_service):
    client = gateway_service["client"]
    account_id = "acct-gw-order"

    client.post(
        "/events",
        json=_event_payload(
            event_id="evt-2",
            account_id=account_id,
            event_type="CREDIT",
            amount="20.00",
            timestamp="2026-05-15T14:05:00Z",
        ),
    )
    client.post(
        "/events",
        json=_event_payload(
            event_id="evt-1",
            account_id=account_id,
            event_type="CREDIT",
            amount="10.00",
            timestamp="2026-05-15T14:02:11Z",
        ),
    )
    client.post(
        "/events",
        json=_event_payload(
            event_id="evt-3",
            account_id=account_id,
            event_type="DEBIT",
            amount="5.00",
            timestamp="2026-05-15T14:06:00Z",
        ),
    )

    response = client.get(f"/events?account={account_id}")
    assert response.status_code == 200
    assert [item["eventId"] for item in response.json()] == ["evt-1", "evt-2", "evt-3"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        _event_payload(
            event_id="evt-invalid-amount",
            account_id="acct-invalid",
            event_type="CREDIT",
            amount="0",
            timestamp="2026-05-15T14:02:11Z",
        ),
        _event_payload(
            event_id="evt-invalid-type",
            account_id="acct-invalid",
            event_type="TRANSFER",
            amount="10.00",
            timestamp="2026-05-15T14:02:11Z",
        ),
    ],
)
def test_validation_errors_return_422(gateway_service, payload):
    client = gateway_service["client"]
    response = client.post("/events", json=payload)
    assert response.status_code == 422


def test_account_service_unavailable_returns_503_and_event_not_stored(gateway_service):
    client = gateway_service["client"]
    module = gateway_service["module"]
    fake_client = gateway_service["fake_client"]

    fake_client.error = module.AccountServiceUnavailableError(
        "Account service is unavailable",
        reason="timeout",
        attempts=1,
    )

    response = client.post(
        "/events",
        json=_event_payload(
            event_id="evt-gw-unavailable",
            account_id="acct-gw-unavailable",
            event_type="CREDIT",
            amount="90.00",
            timestamp="2026-05-15T14:02:11Z",
        ),
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["error"] == "account_service_unavailable"
    assert detail["eventId"] == "evt-gw-unavailable"
    assert detail["traceId"]
    assert len(fake_client.calls) == 1

    lookup = client.get("/events/evt-gw-unavailable")
    assert lookup.status_code == 404


def test_trace_header_is_returned_and_matches_input(gateway_service):
    client = gateway_service["client"]

    response = client.post(
        "/events",
        headers={"X-Trace-Id": "trace-gateway-123"},
        json=_event_payload(
            event_id="evt-gw-trace",
            account_id="acct-gw-trace",
            event_type="CREDIT",
            amount="1.00",
            timestamp="2026-05-15T14:02:11Z",
        ),
    )

    assert response.status_code == 201
    assert response.headers["X-Trace-Id"] == "trace-gateway-123"


def test_metrics_endpoint_reports_request_and_custom_counters(gateway_service):
    client = gateway_service["client"]

    base_payload = _event_payload(
        event_id="evt-metrics-1",
        account_id="acct-metrics-1",
        event_type="CREDIT",
        amount="10.00",
        timestamp="2026-05-15T14:02:11Z",
    )

    created = client.post("/events", json=base_payload)
    duplicate = client.post("/events", json=base_payload)

    invalid_payload = dict(base_payload)
    invalid_payload["amount"] = "0"
    invalid = client.post("/events", json=invalid_payload)

    fetched = client.get("/events/evt-metrics-1")

    assert created.status_code == 201
    assert duplicate.status_code == 200
    assert invalid.status_code == 422
    assert fetched.status_code == 200

    metrics_response = client.get("/metrics")
    assert metrics_response.status_code == 200
    metrics_payload = metrics_response.json()

    assert metrics_payload["service"] == "gateway"
    assert metrics_payload["uptimeSeconds"] >= 0
    assert metrics_payload["requests"]["total"] >= 4
    assert metrics_payload["requests"]["byEndpoint"]["POST /events"] >= 3
    assert metrics_payload["requests"]["byStatusCode"]["201"] >= 1
    assert metrics_payload["requests"]["byStatusCode"]["200"] >= 1
    assert metrics_payload["requests"]["byStatusCode"]["422"] >= 1

    assert metrics_payload["latencyMs"]["count"] >= 4
    assert metrics_payload["latencyMs"]["min"] >= 0
    assert metrics_payload["latencyMs"]["max"] >= metrics_payload["latencyMs"]["min"]

    assert metrics_payload["custom"]["eventsAccepted"] == 1
    assert metrics_payload["custom"]["duplicateEvents"] == 1
    assert metrics_payload["custom"]["validationErrors"] >= 1
    assert metrics_payload["custom"]["accountServiceFailures"] == 0


def test_concurrent_duplicate_requests_call_downstream_once(gateway_service):
    client = gateway_service["client"]
    fake_client = gateway_service["fake_client"]

    fake_client.delay_seconds = 0.2
    payload = _event_payload(
        event_id="evt-gw-race",
        account_id="acct-gw-race",
        event_type="CREDIT",
        amount="15.00",
        timestamp="2026-05-15T14:02:11Z",
    )

    statuses: list[int] = []

    def worker() -> None:
        response = client.post("/events", json=payload)
        statuses.append(response.status_code)

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    second.start()
    first.join()
    second.join()

    assert sorted(statuses) == [200, 201]
    assert len(fake_client.calls) == 1
