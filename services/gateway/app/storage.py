import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any


class GatewayStorage:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    event_timestamp TEXT NOT NULL,
                    metadata_json TEXT,
                    created_at TEXT NOT NULL,
                    account_applied INTEGER NOT NULL DEFAULT 0,
                    account_duplicate INTEGER NOT NULL DEFAULT 0,
                    account_balance TEXT,
                    account_response_json TEXT
                )
                """
            )
            conn.commit()

    def check_connection(self) -> bool:
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def create_event_if_absent(
        self,
        *,
        event_id: str,
        account_id: str,
        event_type: str,
        amount: Decimal,
        currency: str,
        event_timestamp: str,
        metadata: dict[str, Any] | None,
        created_at: str,
        account_applied: bool = True,
        account_duplicate: bool = False,
        account_balance: Decimal | None = None,
        account_response: dict[str, Any] | None = None,
    ) -> bool:
        metadata_json = json.dumps(metadata) if metadata is not None else None
        account_response_json = json.dumps(account_response) if account_response is not None else None
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                """
                INSERT INTO events (
                    event_id,
                    account_id,
                    event_type,
                    amount,
                    currency,
                    event_timestamp,
                    metadata_json,
                    created_at,
                    account_applied,
                    account_duplicate,
                    account_balance,
                    account_response_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO NOTHING
                """,
                (
                    event_id,
                    account_id,
                    event_type,
                    str(amount),
                    currency,
                    event_timestamp,
                    metadata_json,
                    created_at,
                    1 if account_applied else 0,
                    1 if account_duplicate else 0,
                    str(account_balance) if account_balance is not None else None,
                    account_response_json,
                ),
            )
            conn.commit()
            return cursor.rowcount == 1

    def update_event_application(
        self,
        *,
        event_id: str,
        applied: bool,
        account_duplicate: bool,
        account_balance: Decimal | None,
        account_response: dict[str, Any] | None,
    ) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                UPDATE events
                SET
                    account_applied = ?,
                    account_duplicate = ?,
                    account_balance = ?,
                    account_response_json = ?
                WHERE event_id = ?
                """,
                (
                    1 if applied else 0,
                    1 if account_duplicate else 0,
                    str(account_balance) if account_balance is not None else None,
                    json.dumps(account_response) if account_response is not None else None,
                    event_id,
                ),
            )
            conn.commit()

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT
                    event_id,
                    account_id,
                    event_type,
                    amount,
                    currency,
                    event_timestamp,
                    metadata_json,
                    account_applied,
                    account_duplicate
                FROM events
                WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
        return self._to_event_dict(row)

    def list_events_by_account(self, account_id: str) -> list[dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT
                    event_id,
                    account_id,
                    event_type,
                    amount,
                    currency,
                    event_timestamp,
                    metadata_json,
                    account_applied,
                    account_duplicate
                FROM events
                WHERE account_id = ?
                ORDER BY event_timestamp ASC, event_id ASC
                """,
                (account_id,),
            ).fetchall()
        return [event for event in (self._to_event_dict(row) for row in rows) if event is not None]

    @staticmethod
    def _to_event_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None

        metadata_json = row["metadata_json"]
        metadata = json.loads(metadata_json) if metadata_json else None
        return {
            "event_id": row["event_id"],
            "account_id": row["account_id"],
            "event_type": row["event_type"],
            "amount": Decimal(row["amount"]),
            "currency": row["currency"],
            "event_timestamp": row["event_timestamp"],
            "metadata": metadata,
            "applied": bool(row["account_applied"]),
            "duplicate": False,
        }
