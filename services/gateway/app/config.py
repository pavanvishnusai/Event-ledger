import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    service_name: str
    host: str
    port: int
    db_path: Path
    account_service_url: str
    account_service_timeout_seconds: float
    account_service_max_retries: int
    account_service_backoff_base_seconds: float


def load_settings() -> Settings:
    default_db_path = Path(__file__).resolve().parents[1] / "gateway.db"
    return Settings(
        service_name=os.getenv("SERVICE_NAME", "gateway"),
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        db_path=Path(os.getenv("GATEWAY_DB_PATH", str(default_db_path))),
        account_service_url=os.getenv("ACCOUNT_SERVICE_URL", "http://localhost:8001").rstrip("/"),
        account_service_timeout_seconds=float(os.getenv("ACCOUNT_SERVICE_TIMEOUT_SECONDS", "2")),
        account_service_max_retries=max(0, int(os.getenv("ACCOUNT_SERVICE_MAX_RETRIES", "2"))),
        account_service_backoff_base_seconds=float(os.getenv("ACCOUNT_SERVICE_BACKOFF_BASE_SECONDS", "0.2")),
    )
