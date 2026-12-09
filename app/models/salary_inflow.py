import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base
from app.core.db_utils import in_values


class SalaryInflowStatus(StrEnum):
    CONFIRMED = "confirmed"


class SalaryInflow(Base):
    __tablename__ = "salary_inflows"
    __table_args__ = (
        CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_salary_inflows_provider_nonempty",
        ),
        CheckConstraint(
            "length(trim(provider_reference)) > 0",
            name="ck_salary_inflows_provider_ref_nonempty",
        ),
        CheckConstraint(
            "amount_minor > 0",
            name="ck_salary_inflows_amount_pos",
        ),
        CheckConstraint(
            "allocated_amount_minor >= 0 AND allocated_amount_minor <= amount_minor",
            name="ck_salary_inflows_allocated_bounds",
        ),
        CheckConstraint(
            "fee_minor >= 0",
            name="ck_salary_inflows_fee_nonneg",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_salary_inflows_currency_iso3",
        ),
        CheckConstraint(
            "pay_cycle ~ '^[0-9]{4}-[0-9]{2}$'",
            name="ck_salary_inflows_pay_cycle_format",
        ),
        CheckConstraint(
            in_values("status", SalaryInflowStatus),
            name="ck_salary_inflows_status_valid",
        ),
        UniqueConstraint(
            "provider",
            "provider_reference",
            name="uq_salary_inflows_provider_reference",
        ),
        Index("ix_salary_inflows_user_id", "user_id"),
        Index("ix_salary_inflows_salary_account_id", "salary_account_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    salary_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("salary_accounts.id", ondelete="RESTRICT"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated_amount_minor: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    fee_minor: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    pay_cycle: Mapped[str] = mapped_column(String(7), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        default=SalaryInflowStatus.CONFIRMED.value,
        server_default=text("'confirmed'"),
        nullable=False,
    )
    is_admin_test: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    journal_entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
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
