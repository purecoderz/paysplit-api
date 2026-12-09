from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.models.split_rule import SplitRule, SplitRuleMethod, SplitRuleStatus


class LinkedRuleSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    method: SplitRuleMethod
    fixed_amount_minor: int | None
    percentage_bps: int | None
    priority: int
    status: SplitRuleStatus


class SplitRuleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    wallet_id: UUID | None = None
    beneficiary_id: UUID | None = None
    method: SplitRuleMethod
    fixed_amount_minor: StrictInt | None = None
    percentage_bps: StrictInt | None = None
    priority: StrictInt = Field(ge=1, le=10)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Rule name cannot be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_destination_and_allocation(self) -> "SplitRuleCreate":
        if (self.wallet_id is None) == (self.beneficiary_id is None):
            raise ValueError(
                "Provide exactly one of wallet_id or beneficiary_id."
            )

        if self.method is SplitRuleMethod.FIXED:
            if self.fixed_amount_minor is None or self.fixed_amount_minor <= 0:
                raise ValueError(
                    "fixed_amount_minor must be a positive integer for fixed rules."
                )
            if self.percentage_bps is not None:
                raise ValueError(
                    "percentage_bps must be null for fixed rules."
                )
        else:
            if (
                self.percentage_bps is None
                or self.percentage_bps < 1
                or self.percentage_bps > 10_000
            ):
                raise ValueError(
                    "percentage_bps must be between 1 and 10000 for percentage rules."
                )
            if self.fixed_amount_minor is not None:
                raise ValueError(
                    "fixed_amount_minor must be null for percentage rules."
                )

        return self


class SplitRuleUpdate(BaseModel):
    # `extra="forbid"` ensures `status` cannot be passed via PATCH; status
    # transitions must go through /activate, /pause, and /resume.
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    wallet_id: UUID | None = None
    beneficiary_id: UUID | None = None
    method: SplitRuleMethod | None = None
    fixed_amount_minor: StrictInt | None = None
    percentage_bps: StrictInt | None = None
    priority: StrictInt | None = Field(default=None, ge=1, le=10)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Rule name cannot be blank.")
        return cleaned


class SplitRuleResponse(BaseModel):
    id: UUID
    name: str
    destination_type: Literal["wallet", "beneficiary"]
    wallet_id: UUID | None
    beneficiary_id: UUID | None
    method: SplitRuleMethod
    fixed_amount_minor: int | None
    percentage_bps: int | None
    priority: int
    status: SplitRuleStatus
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, rule: SplitRule) -> "SplitRuleResponse":
        return cls(
            id=rule.id,
            name=rule.name,
            destination_type="wallet" if rule.wallet_id is not None else "beneficiary",
            wallet_id=rule.wallet_id,
            beneficiary_id=rule.beneficiary_id,
            method=SplitRuleMethod(rule.method),
            fixed_amount_minor=rule.fixed_amount_minor,
            percentage_bps=rule.percentage_bps,
            priority=rule.priority,
            status=SplitRuleStatus(rule.status),
            created_at=rule.created_at,
            updated_at=rule.updated_at,
        )
