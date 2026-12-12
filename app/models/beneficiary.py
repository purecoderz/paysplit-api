import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base
from app.core.db_utils import in_values


class BeneficiaryCategory(StrEnum):
    FAMILY = "family"
    PERSONAL = "personal"
    RENT = "rent"
    UTILITIES = "utilities"
    EDUCATION = "education"
    BILLS = "bills"
    OTHER = "other"


class Beneficiary(Base):
    __tablename__ = "beneficiaries"
    __table_args__ = (
        CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_beneficiaries_name_nonempty",
        ),
        CheckConstraint(
            in_values("category", BeneficiaryCategory),
            name="ck_beneficiaries_category_valid",
        ),
        CheckConstraint(
            "length(trim(bank_name)) > 0",
            name="ck_beneficiaries_bank_name_nonempty",
        ),
        CheckConstraint(
            "length(trim(bank_code)) > 0",
            name="ck_beneficiaries_bank_code_nonempty",
        ),
        CheckConstraint(
            "account_number ~ '^[0-9]{10}$'",
            name="ck_beneficiaries_account_number_10_digits",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_beneficiaries_currency_iso3",
        ),
        Index("ix_beneficiaries_user_id", "user_id"),
        Index(
            "uq_beneficiaries_user_bank_account",
            "user_id",
            "bank_code",
            "account_number",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str] = mapped_column(String(30), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(120), nullable=False)
    bank_code: Mapped[str] = mapped_column(String(20), nullable=False)
    account_number: Mapped[str] = mapped_column(String(10), nullable=False)
    account_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    narration: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_recipient_code: Mapped[str | None] = mapped_column(
        String(120), nullable=True
    )
    currency: Mapped[str] = mapped_column(
        String(3), default="NGN", server_default=text("'NGN'"), nullable=False
    )

    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    @validates("currency")
    def _normalize_currency(self, _key: str, value: str) -> str:
        return value.strip().upper()

    @property
    def account_number_masked(self) -> str:
        return f"******{self.account_number[-4:]}"
