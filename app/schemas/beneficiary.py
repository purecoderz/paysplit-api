from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.beneficiary import Beneficiary, BeneficiaryCategory
from app.schemas.split_rule import LinkedRuleSummary


def _validate_account_number(v: str) -> str:
    cleaned = v.strip()
    if len(cleaned) != 10 or not cleaned.isdigit():
        raise ValueError("account_number must be exactly 10 digits.")
    return cleaned


def _strip_required(v: str, field_name: str) -> str:
    cleaned = v.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be blank.")
    return cleaned


class BeneficiaryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    category: BeneficiaryCategory
    bank_name: str = Field(min_length=1, max_length=120)
    bank_code: str = Field(min_length=1, max_length=20)
    account_number: str = Field(min_length=10, max_length=10)
    account_name: str | None = Field(default=None, max_length=150)
    narration: str | None = Field(default=None, max_length=255)

    @field_validator("name")
    @classmethod
    def _val_name(cls, v: str) -> str:
        return _strip_required(v, "name")

    @field_validator("bank_name")
    @classmethod
    def _val_bank_name(cls, v: str) -> str:
        return _strip_required(v, "bank_name")

    @field_validator("bank_code")
    @classmethod
    def _val_bank_code(cls, v: str) -> str:
        return _strip_required(v, "bank_code")

    @field_validator("account_number")
    @classmethod
    def _val_account_number(cls, v: str) -> str:
        return _validate_account_number(v)

    @field_validator("account_name", "narration")
    @classmethod
    def _strip_optional(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class BeneficiaryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: BeneficiaryCategory | None = None
    bank_name: str | None = Field(default=None, min_length=1, max_length=120)
    bank_code: str | None = Field(default=None, min_length=1, max_length=20)
    account_number: str | None = Field(default=None, min_length=10, max_length=10)
    account_name: str | None = Field(default=None, max_length=150)
    narration: str | None = Field(default=None, max_length=255)

    @field_validator("name")
    @classmethod
    def _val_name(cls, v: str | None) -> str | None:
        return None if v is None else _strip_required(v, "name")

    @field_validator("bank_name")
    @classmethod
    def _val_bank_name(cls, v: str | None) -> str | None:
        return None if v is None else _strip_required(v, "bank_name")

    @field_validator("bank_code")
    @classmethod
    def _val_bank_code(cls, v: str | None) -> str | None:
        return None if v is None else _strip_required(v, "bank_code")

    @field_validator("account_number")
    @classmethod
    def _val_account_number(cls, v: str | None) -> str | None:
        return None if v is None else _validate_account_number(v)

    @field_validator("account_name", "narration")
    @classmethod
    def _strip_optional(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class BeneficiaryResponse(BaseModel):
    id: UUID
    name: str
    category: BeneficiaryCategory
    bank_name: str
    bank_code: str
    account_number_masked: str
    account_name: str | None
    narration: str | None
    currency: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, beneficiary: Beneficiary) -> "BeneficiaryResponse":
        return cls(
            id=beneficiary.id,
            name=beneficiary.name,
            category=BeneficiaryCategory(beneficiary.category),
            bank_name=beneficiary.bank_name,
            bank_code=beneficiary.bank_code,
            account_number_masked=beneficiary.account_number_masked,
            account_name=beneficiary.account_name,
            narration=beneficiary.narration,
            currency=beneficiary.currency,
            created_at=beneficiary.created_at,
            updated_at=beneficiary.updated_at,
        )


class BeneficiaryDetailResponse(BeneficiaryResponse):
    linked_rule: LinkedRuleSummary | None = None

    @classmethod
    def from_model_with_rule(
        cls,
        beneficiary: Beneficiary,
        *,
        linked_rule: LinkedRuleSummary | None,
    ) -> "BeneficiaryDetailResponse":
        base = BeneficiaryResponse.from_model(beneficiary)
        return cls(**base.model_dump(), linked_rule=linked_rule)
