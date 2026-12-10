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
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base
from app.core.db_utils import in_values


class AdminPayInRunStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class AdminPayInRun(Base):
    __tablename__ = "admin_payin_runs"
    __table_args__ = (
        CheckConstraint(
            "amount_minor > 0",
            name="ck_admin_payin_runs_amount_pos",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_admin_payin_runs_currency_iso3",
        ),
        CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_admin_payin_runs_provider_nonempty",
        ),
        CheckConstraint(
            "length(trim(provider_reference)) > 0",
            name="ck_admin_payin_runs_provider_ref_nonempty",
        ),
        CheckConstraint(
            "idempotency_key IS NULL OR length(trim(idempotency_key)) > 0",
            name="ck_admin_payin_runs_idempotency_key_nonempty",
        ),
        CheckConstraint(
            in_values("status", AdminPayInRunStatus),
            name="ck_admin_payin_runs_status_valid",
        ),
        Index(
            "ix_admin_payin_runs_target_user_created",
            "target_user_id",
            "created_at",
        ),
        Index(
            "ix_admin_payin_runs_admin_user_created",
            "admin_user_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    target_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    salary_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("salary_accounts.id", ondelete="RESTRICT"), nullable=False
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_reference: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True
    )
    salary_inflow_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("salary_inflows.id", ondelete="RESTRICT"), nullable=True
    )
    split_execution_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("split_executions.id", ondelete="RESTRICT"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(20),
        default=AdminPayInRunStatus.PENDING.value,
        server_default=text(f"'{AdminPayInRunStatus.PENDING.value}'"),
        nullable=False,
    )
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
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
