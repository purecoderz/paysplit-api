import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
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


class WalletCategory(StrEnum):
    SAVINGS = "savings"
    EMERGENCY = "emergency"
    RENT = "rent"
    BILLS = "bills"
    EDUCATION = "education"
    TRAVEL = "travel"
    INVESTMENT = "investment"
    OTHER = "other"


class Wallet(Base):
    __tablename__ = "wallets"
    __table_args__ = (
        CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_wallets_name_nonempty",
        ),
        CheckConstraint(
            in_values("category", WalletCategory),
            name="ck_wallets_category_valid",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_wallets_currency_iso3",
        ),
        CheckConstraint(
            "target_minor IS NULL OR target_minor > 0",
            name="ck_wallets_target_minor_pos",
        ),
        Index("ix_wallets_user_id", "user_id"),
        Index(
            "uq_wallets_user_lower_name_active",
            "user_id",
            text("lower(name)"),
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
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    currency: Mapped[str] = mapped_column(
        String(3), default="NGN", server_default=text("'NGN'"), nullable=False
    )
    target_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ledger_accounts.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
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
