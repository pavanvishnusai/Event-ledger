from __future__ import annotations

import importlib
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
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


class InProcessAccountClient:
    def __init__(self, client: TestClient, trace_getter: Callable[[], str]):
        self.client = client
        self.trace_getter = trace_getter
        self.forwarded_trace_ids: list[str] = []
        self.account_response_trace_ids: list[str] = []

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
        trace_id = self.trace_getter()
        self.forwarded_trace_ids.append(trace_id)

        response = self.client.post(
            f"/accounts/{account_id}/transactions",
            headers={"X-Trace-Id": trace_id},
            json={
                "eventId": event_id,
                "type": event_type,
                "amount": str(amount),
                "currency": currency,
                "eventTimestamp": event_timestamp,
                "metadata": metadata,
            },
        )

        self.account_response_trace_ids.append(response.headers.get("X-Trace-Id", ""))
        assert response.status_code in {200, 201}
        return response.json()


@pytest.fixture
def integration_clients(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    gateway_root = repo_root / "services" / "gateway"
    account_root = repo_root / "services" / "account_service"

    gateway_db = tmp_path / "gateway_integration.db"
    account_db = tmp_path / "account_integration.db"

    monkeypatch.setenv("GATEWAY_DB_PATH", str(gateway_db))
    monkeypatch.setenv("ACCOUNT_DB_PATH", str(account_db))
    monkeypatch.setenv("ACCOUNT_SERVICE_MAX_RETRIES", "0")
    monkeypatch.setenv("ACCOUNT_SERVICE_BACKOFF_BASE_SECONDS", "0")

    gateway_module = load_service_main(gateway_root, f"gateway_integration_{uuid4().hex}")
    account_module = load_service_main(account_root, f"account_integration_{uuid4().hex}")

    gateway_module.storage = gateway_module.GatewayStorage(gateway_db)
    gateway_module.storage.init_db()
    account_module.storage = account_module.AccountStorage(account_db)
    account_module.storage.init_db()

    with TestClient(account_module.app) as account_client:
        adapter = InProcessAccountClient(account_client, gateway_module.get_trace_id)
        gateway_module.account_client = adapter

        with TestClient(gateway_module.app) as gateway_client:
            yield {
                "gateway_client": gateway_client,
                "account_client": account_client,
                "adapter": adapter,
            }


def test_full_gateway_to_account_flow_with_trace_propagation(integration_clients):
    gateway_client = integration_clients["gateway_client"]
    account_client = integration_clients["account_client"]
    adapter = integration_clients["adapter"]

    trace_id = "integration-trace-123"
    account_id = "acct-integration-1"

    response = gateway_client.post(
        "/events",
        headers={"X-Trace-Id": trace_id},
        json={
            "eventId": "evt-integration-1",
            "accountId": account_id,
            "type": "CREDIT",
            "amount": "42.50",
            "currency": "USD",
            "eventTimestamp": "2026-05-15T14:02:11Z",
            "metadata": {"source": "integration-test"},
        },
    )

    assert response.status_code == 201
    assert response.headers["X-Trace-Id"] == trace_id
    assert adapter.forwarded_trace_ids == [trace_id]
    assert adapter.account_response_trace_ids == [trace_id]

    balance_response = account_client.get(
        f"/accounts/{account_id}/balance",
        headers={"X-Trace-Id": trace_id},
    )
    assert balance_response.status_code == 200
    assert Decimal(balance_response.json()["balance"]) == Decimal("42.50")
