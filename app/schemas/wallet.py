from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.models.wallet import Wallet, WalletCategory
from app.schemas.split_rule import LinkedRuleSummary


class WalletCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    category: WalletCategory
    description: str | None = Field(default=None, max_length=255)
    target_minor: StrictInt | None = Field(default=None, gt=0)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Wallet name cannot be blank.")
        return cleaned

    @field_validator("description")
    @classmethod
    def _strip_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class WalletUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: WalletCategory | None = None
    description: str | None = Field(default=None, max_length=255)
    target_minor: StrictInt | None = Field(default=None, gt=0)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Wallet name cannot be blank.")
        return cleaned

    @field_validator("description")
    @classmethod
    def _strip_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class WalletResponse(BaseModel):
    id: UUID
    name: str
    category: WalletCategory
    description: str | None
    currency: str
    target_minor: int | None
    balance_minor: int
    target_progress_pct: float | None
    linked_rule: LinkedRuleSummary | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(
        cls,
        wallet: Wallet,
        *,
        balance_minor: int,
        linked_rule: LinkedRuleSummary | None,
    ) -> "WalletResponse":
        progress: float | None = None
        if wallet.target_minor is not None and wallet.target_minor > 0:
            progress = round((balance_minor / wallet.target_minor) * 100, 2)
        return cls(
            id=wallet.id,
            name=wallet.name,
            category=WalletCategory(wallet.category),
            description=wallet.description,
            currency=wallet.currency,
            target_minor=wallet.target_minor,
            balance_minor=balance_minor,
            target_progress_pct=progress,
            linked_rule=linked_rule,
            created_at=wallet.created_at,
            updated_at=wallet.updated_at,
        )
