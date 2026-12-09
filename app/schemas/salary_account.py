from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SalaryAccountResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    provider: str
    account_number: str
    account_name: str
    bank_name: str
    bank_code: str
    currency: str
    status: str
    available_balance_minor: int
    pending_reserved_minor: int
    created_at: datetime
    updated_at: datetime


class BankResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    code: str
    country: str
    currency: str


class ResolveAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bank_code: str = Field(min_length=1, max_length=32)
    account_number: str = Field(pattern=r"^[0-9]{10}$")

    @field_validator("bank_code")
    @classmethod
    def _strip_bank_code(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("bank_code cannot be empty.")
        return cleaned


class ResolveAccountResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bank_code: str
    account_number: str
    account_name: str


class WebhookAckResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["processed", "duplicate", "ignored"]
    event_id: str
    inflow_id: UUID | None = None
