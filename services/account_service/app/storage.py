import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any


class AccountStorage:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    event_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    event_timestamp TEXT NOT NULL,
                    metadata_json TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_transactions_account_event_ts
                ON transactions(account_id, event_timestamp DESC)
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

    def apply_transaction_if_absent(
        self,
        *,
        account_id: str,
        event_id: str,
        event_type: str,
        amount: Decimal,
        currency: str,
        event_timestamp: str,
        metadata: dict[str, Any] | None,
        created_at: str,
    ) -> dict[str, Any]:
        metadata_json = json.dumps(metadata) if metadata is not None else None

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                """
                INSERT INTO transactions (
                    event_id,
                    account_id,
                    event_type,
                    amount,
                    currency,
                    event_timestamp,
                    metadata_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )

            inserted = cursor.rowcount == 1
            existing_event = self._get_transaction_by_event_id(conn, event_id)
            resolved_account_id = existing_event["account_id"] if existing_event is not None else account_id
            balance = self._compute_balance(conn, resolved_account_id)
            known_currency = self._get_known_currency(conn, resolved_account_id)
            conn.commit()

        return {
            "account_id": resolved_account_id,
            "event_id": event_id,
            "applied": inserted,
            "duplicate": not inserted,
            "balance": balance,
            "currency": known_currency,
        }

    def get_balance(self, account_id: str) -> dict[str, Any]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            balance = self._compute_balance(conn, account_id)
            known_currency = self._get_known_currency(conn, account_id)

        return {
            "account_id": account_id,
            "balance": balance,
            "currency": known_currency,
        }

    def get_account_details(self, account_id: str) -> dict[str, Any]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            balance = self._compute_balance(conn, account_id)
            known_currency = self._get_known_currency(conn, account_id)
            rows = conn.execute(
                """
                SELECT
                    event_id,
                    event_type,
                    amount,
                    currency,
                    event_timestamp,
                    metadata_json
                FROM transactions
                WHERE account_id = ?
                ORDER BY event_timestamp DESC, event_id DESC
                """,
                (account_id,),
            ).fetchall()

        return {
            "account_id": account_id,
            "balance": balance,
            "currency": known_currency,
            "recent_transactions": [self._to_transaction_dict(row) for row in rows],
        }

    @staticmethod
    def _get_transaction_by_event_id(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT event_id, account_id, event_type, amount, currency, event_timestamp, metadata_json
            FROM transactions
            WHERE event_id = ?
            """,
            (event_id,),
        ).fetchone()
        if row is None:
            return None
        return AccountStorage._to_transaction_dict(row)

    @staticmethod
    def _compute_balance(conn: sqlite3.Connection, account_id: str) -> Decimal:
        rows = conn.execute(
            """
            SELECT event_type, amount
            FROM transactions
            WHERE account_id = ?
            """,
            (account_id,),
        ).fetchall()

        balance = Decimal("0")
        for row in rows:
            amount = Decimal(row["amount"])
            if row["event_type"] == "CREDIT":
                balance += amount
            else:
                balance -= amount
        return balance

    @staticmethod
    def _get_known_currency(conn: sqlite3.Connection, account_id: str) -> str | None:
        row = conn.execute(
            """
            SELECT currency
            FROM transactions
            WHERE account_id = ?
            ORDER BY event_timestamp DESC, event_id DESC
            LIMIT 1
            """,
            (account_id,),
        ).fetchone()
        if row is None:
            return None
        return row["currency"]

    @staticmethod
    def _to_transaction_dict(row: sqlite3.Row) -> dict[str, Any]:
        metadata_json = row["metadata_json"]
        metadata = json.loads(metadata_json) if metadata_json else None
        account_id = row["account_id"] if "account_id" in row.keys() else None
        return {
            "event_id": row["event_id"],
            "account_id": account_id,
            "event_type": row["event_type"],
            "amount": Decimal(row["amount"]),
            "currency": row["currency"],
            "event_timestamp": row["event_timestamp"],
            "metadata": metadata,
        }
