import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    service_name: str
    host: str
    port: int
    db_path: Path


def load_settings() -> Settings:
    default_db_path = Path(__file__).resolve().parents[1] / "account_service.db"
    return Settings(
        service_name=os.getenv("SERVICE_NAME", "account_service"),
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8001")),
        db_path=Path(os.getenv("ACCOUNT_DB_PATH", str(default_db_path))),
    )

