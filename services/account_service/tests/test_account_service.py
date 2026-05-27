from __future__ import annotations

import importlib
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType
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


def _transaction_payload(
    *,
    event_id: str,
    event_type: str,
    amount: str,
    timestamp: str,
) -> dict[str, object]:
    return {
        "eventId": event_id,
        "type": event_type,
        "amount": amount,
        "currency": "USD",
        "eventTimestamp": timestamp,
        "metadata": {"source": "pytest"},
    }


@pytest.fixture
def account_service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    service_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "account_service_test.db"

    monkeypatch.setenv("ACCOUNT_DB_PATH", str(db_path))

    module = load_service_main(service_root, f"account_service_test_{uuid4().hex}")
    module.storage = module.AccountStorage(db_path)
    module.storage.init_db()

    with TestClient(module.app) as client:
        yield {"client": client, "module": module}


def test_credit_transaction_creates_balance(account_service):
    client = account_service["client"]

    response = client.post(
        "/accounts/acct-1/transactions",
        json=_transaction_payload(
            event_id="evt-credit-1",
            event_type="CREDIT",
            amount="150.00",
            timestamp="2026-05-15T14:02:11Z",
        ),
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["applied"] is True
    assert payload["duplicate"] is False
    assert Decimal(payload["balance"]) == Decimal("150.00")


def test_debit_transaction_subtracts_from_balance(account_service):
    client = account_service["client"]

    client.post(
        "/accounts/acct-2/transactions",
        json=_transaction_payload(
            event_id="evt-credit-2",
            event_type="CREDIT",
            amount="200.00",
            timestamp="2026-05-15T14:00:00Z",
        ),
    )

    response = client.post(
        "/accounts/acct-2/transactions",
        json=_transaction_payload(
            event_id="evt-debit-2",
            event_type="DEBIT",
            amount="80.00",
            timestamp="2026-05-15T14:05:00Z",
        ),
    )
    assert response.status_code == 201

    balance_response = client.get("/accounts/acct-2/balance")
    assert balance_response.status_code == 200
    assert Decimal(balance_response.json()["balance"]) == Decimal("120.00")


def test_duplicate_event_id_does_not_apply_twice(account_service):
    client = account_service["client"]
    payload = _transaction_payload(
        event_id="evt-dup-1",
        event_type="CREDIT",
        amount="55.00",
        timestamp="2026-05-15T14:02:11Z",
    )

    first = client.post("/accounts/acct-3/transactions", json=payload)
    second = client.post("/accounts/acct-3/transactions", json=payload)

    assert first.status_code == 201
    assert second.status_code == 200
    second_payload = second.json()
    assert second_payload["applied"] is False
    assert second_payload["duplicate"] is True
    assert Decimal(second_payload["balance"]) == Decimal("55.00")


def test_unknown_account_balance_is_zero(account_service):
    client = account_service["client"]

    response = client.get("/accounts/acct-missing/balance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountId"] == "acct-missing"
    assert Decimal(payload["balance"]) == Decimal("0")
    assert payload["currency"] is None


def test_get_account_returns_recent_transactions_descending(account_service):
    client = account_service["client"]
    account_id = "acct-4"

    client.post(
        f"/accounts/{account_id}/transactions",
        json=_transaction_payload(
            event_id="evt-old",
            event_type="CREDIT",
            amount="10.00",
            timestamp="2026-05-15T12:00:00Z",
        ),
    )
    client.post(
        f"/accounts/{account_id}/transactions",
        json=_transaction_payload(
            event_id="evt-new",
            event_type="DEBIT",
            amount="2.00",
            timestamp="2026-05-15T14:00:00Z",
        ),
    )
    client.post(
        f"/accounts/{account_id}/transactions",
        json=_transaction_payload(
            event_id="evt-mid",
            event_type="CREDIT",
            amount="5.00",
            timestamp="2026-05-15T13:00:00Z",
        ),
    )

    response = client.get(f"/accounts/{account_id}")
    assert response.status_code == 200
    payload = response.json()

    assert Decimal(payload["balance"]) == Decimal("13.00")
    assert [item["eventId"] for item in payload["recentTransactions"]] == [
        "evt-new",
        "evt-mid",
        "evt-old",
    ]


def test_trace_header_is_preserved_when_supplied(account_service):
    client = account_service["client"]

    response = client.get(
        "/accounts/acct-trace/balance",
        headers={"X-Trace-Id": "trace-account-123"},
    )

    assert response.status_code == 200
    assert response.headers["X-Trace-Id"] == "trace-account-123"


def test_metrics_endpoint_reports_request_and_custom_counters(account_service):
    client = account_service["client"]
    account_id = "acct-metrics"

    base_payload = _transaction_payload(
        event_id="evt-metrics-1",
        event_type="CREDIT",
        amount="25.00",
        timestamp="2026-05-15T14:02:11Z",
    )

    first = client.post(f"/accounts/{account_id}/transactions", json=base_payload)
    duplicate = client.post(f"/accounts/{account_id}/transactions", json=base_payload)
    balance = client.get(f"/accounts/{account_id}/balance")

    assert first.status_code == 201
    assert duplicate.status_code == 200
    assert balance.status_code == 200

    metrics_response = client.get("/metrics")
    assert metrics_response.status_code == 200
    metrics_payload = metrics_response.json()

    assert metrics_payload["service"] == "account_service"
    assert metrics_payload["uptimeSeconds"] >= 0
    assert metrics_payload["requests"]["total"] >= 3
    assert metrics_payload["requests"]["byEndpoint"]["POST /accounts/{account_id}/transactions"] >= 2
    assert metrics_payload["requests"]["byEndpoint"]["GET /accounts/{account_id}/balance"] >= 1
    assert metrics_payload["requests"]["byStatusCode"]["201"] >= 1
    assert metrics_payload["requests"]["byStatusCode"]["200"] >= 2

    assert metrics_payload["latencyMs"]["count"] >= 3
    assert metrics_payload["latencyMs"]["min"] >= 0
    assert metrics_payload["latencyMs"]["max"] >= metrics_payload["latencyMs"]["min"]

    assert metrics_payload["custom"]["transactionsApplied"] == 1
    assert metrics_payload["custom"]["duplicateTransactions"] == 1
    assert metrics_payload["custom"]["balanceRequests"] == 1
