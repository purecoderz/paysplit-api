import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base
from app.core.db_utils import in_values


class OutboundTransferStatus(StrEnum):
    PENDING = "pending"
    RETRYING = "retrying"
    SUCCESS = "success"
    FAILED = "failed"
    REVERSED = "reversed"


FINALIZED_TRANSFER_STATUSES: frozenset[str] = frozenset(
    {
        OutboundTransferStatus.SUCCESS.value,
        OutboundTransferStatus.REVERSED.value,
    }
)

LIMIT_COUNTED_TRANSFER_STATUSES: tuple[str, ...] = (
    OutboundTransferStatus.PENDING.value,
    OutboundTransferStatus.RETRYING.value,
    OutboundTransferStatus.SUCCESS.value,
)


def build_transfer_idempotency_key(split_allocation_id: uuid.UUID) -> str:
    """Deterministic, unique, <= 50-char lowercase reference for Paystack & DB."""
    return f"ps-{split_allocation_id.hex}"


class OutboundTransfer(Base):
    __tablename__ = "outbound_transfers"
    __table_args__ = (
        CheckConstraint(
            "length(idempotency_key) >= 1 AND length(idempotency_key) <= 50 "
            "AND idempotency_key ~ '^[a-z0-9_-]+$'",
            name="ck_outbound_transfers_idempotency_key_format",
        ),
        CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_outbound_transfers_provider_nonempty",
        ),
        CheckConstraint(
            "amount_minor > 0",
            name="ck_outbound_transfers_amount_pos",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_outbound_transfers_currency_iso3",
        ),
        CheckConstraint(
            in_values("status", OutboundTransferStatus),
            name="ck_outbound_transfers_status_valid",
        ),
        CheckConstraint(
            "retry_count >= 0",
            name="ck_outbound_transfers_retry_count_nonneg",
        ),
        Index("ix_outbound_transfers_user_status_created", "user_id", "status", "created_at"),
        Index("ix_outbound_transfers_status_next_retry", "status", "next_retry_at"),
        Index("ix_outbound_transfers_execution_id", "split_execution_id"),
        Index(
            "uq_outbound_transfers_provider_reference",
            "provider",
            "provider_reference",
            unique=True,
            postgresql_where=text("provider_reference IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    split_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_executions.id", ondelete="RESTRICT"), nullable=False
    )
    split_allocation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_allocations.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    beneficiary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="RESTRICT"), nullable=False
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(50), unique=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_recipient_code: Mapped[str | None] = mapped_column(
        String(120), nullable=True
    )
    provider_transfer_code: Mapped[str | None] = mapped_column(
        String(120), nullable=True
    )
    provider_reference: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )

    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        default=OutboundTransferStatus.PENDING.value,
        server_default=text("'pending'"),
        nullable=False,
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    failure_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    reservation_journal_entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    settlement_journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        unique=True,
        nullable=True,
    )
    reversal_journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        unique=True,
        nullable=True,
    )

    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reversed_at: Mapped[datetime | None] = mapped_column(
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

    @validates("provider")
    def _normalize_provider(self, _key: str, value: str) -> str:
        return value.strip().lower()
