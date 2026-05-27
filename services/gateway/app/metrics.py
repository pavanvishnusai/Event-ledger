from __future__ import annotations

from collections import defaultdict
from threading import Lock
from time import perf_counter
from typing import Any


class InMemoryMetrics:
    def __init__(self, *, service_name: str, custom_keys: list[str]):
        self._service_name = service_name
        self._started_at = perf_counter()
        self._lock = Lock()

        self._requests_total = 0
        self._requests_by_endpoint: dict[str, int] = defaultdict(int)
        self._requests_by_status: dict[str, int] = defaultdict(int)

        self._latency_count = 0
        self._latency_sum = 0.0
        self._latency_min: float | None = None
        self._latency_max: float | None = None

        self._custom: dict[str, int] = {key: 0 for key in custom_keys}

    def uptime_seconds(self) -> float:
        return round(perf_counter() - self._started_at, 3)

    def record_request(self, *, method: str, endpoint: str, status_code: int, duration_ms: float) -> None:
        endpoint_key = f"{method} {endpoint}"
        status_key = str(status_code)

        with self._lock:
            self._requests_total += 1
            self._requests_by_endpoint[endpoint_key] += 1
            self._requests_by_status[status_key] += 1

            self._latency_count += 1
            self._latency_sum += duration_ms
            if self._latency_min is None or duration_ms < self._latency_min:
                self._latency_min = duration_ms
            if self._latency_max is None or duration_ms > self._latency_max:
                self._latency_max = duration_ms

    def increment_custom(self, key: str, *, amount: int = 1) -> None:
        with self._lock:
            self._custom[key] = self._custom.get(key, 0) + amount

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            latency_count = self._latency_count
            latency_avg = (self._latency_sum / latency_count) if latency_count else 0.0
            latency_min = self._latency_min if self._latency_min is not None else 0.0
            latency_max = self._latency_max if self._latency_max is not None else 0.0

            return {
                "service": self._service_name,
                "uptimeSeconds": self.uptime_seconds(),
                "requests": {
                    "total": self._requests_total,
                    "byEndpoint": dict(self._requests_by_endpoint),
                    "byStatusCode": dict(self._requests_by_status),
                },
                "latencyMs": {
                    "count": latency_count,
                    "avg": round(latency_avg, 3),
                    "min": round(latency_min, 3),
                    "max": round(latency_max, 3),
                },
                "custom": dict(self._custom),
            }

