from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer, field_validator

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PositiveAmount = Annotated[Decimal, Field(gt=Decimal("0"))]


class ModelBase(BaseModel):
    model_config = ConfigDict(populate_by_name=True, str_strip_whitespace=True)


class EventType(str, Enum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"


class HealthResponse(ModelBase):
    status: str = "ok"
    service: str
    database: str
    uptime_seconds: float = Field(alias="uptimeSeconds")


class TransactionCreateRequest(ModelBase):
    event_id: NonEmptyStr = Field(alias="eventId")
    event_type: EventType = Field(alias="type")
    amount: PositiveAmount
    currency: NonEmptyStr
    event_timestamp: datetime = Field(alias="eventTimestamp")
    metadata: dict[str, Any] | None = None

    @field_validator("event_timestamp")
    @classmethod
    def validate_event_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("eventTimestamp must include a timezone offset")
        return value.astimezone(timezone.utc)

    @field_serializer("amount")
    def serialize_amount(self, value: Decimal) -> str:
        return format(value, "f")

    @field_serializer("event_timestamp")
    def serialize_event_timestamp(self, value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class TransactionApplyResponse(ModelBase):
    account_id: str = Field(alias="accountId")
    event_id: str = Field(alias="eventId")
    applied: bool
    duplicate: bool
    balance: Decimal
    currency: str | None = None

    @field_serializer("balance")
    def serialize_balance(self, value: Decimal) -> str:
        return format(value, "f")


class BalanceResponse(ModelBase):
    account_id: str = Field(alias="accountId")
    balance: Decimal
    currency: str | None = None

    @field_serializer("balance")
    def serialize_balance(self, value: Decimal) -> str:
        return format(value, "f")


class TransactionRecord(ModelBase):
    event_id: str = Field(alias="eventId")
    event_type: EventType = Field(alias="type")
    amount: Decimal
    currency: str
    event_timestamp: datetime = Field(alias="eventTimestamp")
    metadata: dict[str, Any] | None = None

    @field_serializer("amount")
    def serialize_amount(self, value: Decimal) -> str:
        return format(value, "f")

    @field_serializer("event_timestamp")
    def serialize_event_timestamp(self, value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class AccountResponse(ModelBase):
    account_id: str = Field(alias="accountId")
    balance: Decimal
    currency: str | None = None
    recent_transactions: list[TransactionRecord] = Field(default_factory=list, alias="recentTransactions")

    @field_serializer("balance")
    def serialize_balance(self, value: Decimal) -> str:
        return format(value, "f")
