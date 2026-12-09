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
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.database import Base
from app.core.db_utils import in_values
from app.models.split_rule import SplitRuleMethod


class SplitTriggerType(StrEnum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"


class SplitExecutionStatus(StrEnum):
    PENDING = "pending"
    SUCCESSFUL = "successful"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"


class SplitAllocationStatus(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    RETRYING = "retrying"


class SplitDestinationType(StrEnum):
    WALLET = "wallet"
    BENEFICIARY = "beneficiary"


class SplitExecution(Base):
    __tablename__ = "split_executions"
    __table_args__ = (
        CheckConstraint(
            "length(trim(reference)) > 0",
            name="ck_split_executions_reference_nonempty",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_split_executions_idempotency_key_nonempty",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_split_executions_currency_iso3",
        ),
        CheckConstraint(
            "pay_cycle ~ '^[0-9]{4}-[0-9]{2}$'",
            name="ck_split_executions_pay_cycle_format",
        ),
        CheckConstraint(
            in_values("trigger_type", SplitTriggerType),
            name="ck_split_executions_trigger_type_valid",
        ),
        CheckConstraint(
            "(trigger_type = 'automatic' AND salary_inflow_id IS NOT NULL) "
            "OR (trigger_type = 'manual')",
            name="ck_split_executions_auto_requires_inflow",
        ),
        CheckConstraint(
            "source_amount_minor > 0",
            name="ck_split_executions_source_amount_pos",
        ),
        CheckConstraint(
            "total_wallet_allocated_minor >= 0",
            name="ck_split_executions_wallet_alloc_nonneg",
        ),
        CheckConstraint(
            "total_beneficiary_allocated_minor >= 0",
            name="ck_split_executions_beneficiary_alloc_nonneg",
        ),
        CheckConstraint(
            "remaining_amount_minor >= 0",
            name="ck_split_executions_remaining_nonneg",
        ),
        CheckConstraint(
            "total_wallet_allocated_minor + total_beneficiary_allocated_minor "
            "+ remaining_amount_minor = source_amount_minor",
            name="ck_split_executions_totals_balance",
        ),
        CheckConstraint(
            in_values("status", SplitExecutionStatus),
            name="ck_split_executions_status_valid",
        ),
        Index("ix_split_executions_user_created", "user_id", "created_at"),
        Index("ix_split_executions_salary_inflow_id", "salary_inflow_id"),
        Index(
            "uq_split_executions_auto_inflow",
            "salary_inflow_id",
            unique=True,
            postgresql_where=text(
                "trigger_type = 'automatic' AND salary_inflow_id IS NOT NULL"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    reference: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    salary_inflow_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("salary_inflows.id", ondelete="RESTRICT"), nullable=True
    )
    pay_cycle: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_wallet_allocated_minor: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    total_beneficiary_allocated_minor: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    remaining_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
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

    allocations: Mapped[list["SplitAllocation"]] = relationship(
        "SplitAllocation",
        back_populates="execution",
        order_by="SplitAllocation.priority_snapshot, SplitAllocation.created_at, SplitAllocation.id",
    )

    @validates("currency")
    def _normalize_currency(self, _key: str, value: str) -> str:
        return value.strip().upper()


class SplitAllocation(Base):
    __tablename__ = "split_allocations"
    __table_args__ = (
        CheckConstraint(
            in_values("destination_type", SplitDestinationType),
            name="ck_split_allocations_destination_type_valid",
        ),
        CheckConstraint(
            "(destination_type = 'wallet' AND wallet_id IS NOT NULL AND beneficiary_id IS NULL) "
            "OR "
            "(destination_type = 'beneficiary' AND beneficiary_id IS NOT NULL AND wallet_id IS NULL)",
            name="ck_split_allocations_destination_matches_fk",
        ),
        CheckConstraint(
            "priority_snapshot >= 1 AND priority_snapshot <= 10",
            name="ck_split_allocations_priority_range",
        ),
        CheckConstraint(
            in_values("allocation_method_snapshot", SplitRuleMethod),
            name="ck_split_allocations_method_valid",
        ),
        CheckConstraint(
            "allocation_value_snapshot > 0",
            name="ck_split_allocations_value_pos",
        ),
        CheckConstraint(
            "requested_amount_minor >= 0",
            name="ck_split_allocations_requested_nonneg",
        ),
        CheckConstraint(
            "available_before_minor >= 0",
            name="ck_split_allocations_available_nonneg",
        ),
        CheckConstraint(
            "allocated_amount_minor >= 0 AND allocated_amount_minor <= requested_amount_minor",
            name="ck_split_allocations_allocated_bounds",
        ),
        CheckConstraint(
            in_values("status", SplitAllocationStatus),
            name="ck_split_allocations_status_valid",
        ),
        Index("ix_split_allocations_execution_id", "split_execution_id"),
        Index("ix_split_allocations_rule_id", "split_rule_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    split_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_executions.id", ondelete="RESTRICT"), nullable=False
    )
    split_rule_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_rules.id", ondelete="RESTRICT"), nullable=False
    )
    destination_type: Mapped[str] = mapped_column(String(20), nullable=False)
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("wallets.id", ondelete="RESTRICT"), nullable=True
    )
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="RESTRICT"), nullable=True
    )

    # Immutable rule & destination snapshots so later edits/deletes never alter history.
    rule_name_snapshot: Mapped[str] = mapped_column(String(100), nullable=False)
    destination_name_snapshot: Mapped[str] = mapped_column(String(120), nullable=False)
    priority_snapshot: Mapped[int] = mapped_column(Integer, nullable=False)
    allocation_method_snapshot: Mapped[str] = mapped_column(String(20), nullable=False)
    allocation_value_snapshot: Mapped[int] = mapped_column(BigInteger, nullable=False)

    requested_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    available_before_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated_amount_minor: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    skip_or_fail_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        unique=True,
        nullable=True,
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

    execution: Mapped[SplitExecution] = relationship(
        "SplitExecution", back_populates="allocations"
    )
