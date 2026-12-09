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
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.db_utils import in_values


class SplitRuleMethod(StrEnum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class SplitRuleStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"


class SplitRule(Base):
    __tablename__ = "split_rules"
    __table_args__ = (
        CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_split_rules_name_nonempty",
        ),
        CheckConstraint(
            "(wallet_id IS NOT NULL AND beneficiary_id IS NULL) "
            "OR (wallet_id IS NULL AND beneficiary_id IS NOT NULL)",
            name="ck_split_rules_exactly_one_destination",
        ),
        CheckConstraint(
            in_values("method", SplitRuleMethod),
            name="ck_split_rules_method_valid",
        ),
        CheckConstraint(
            "(method = 'fixed' AND fixed_amount_minor IS NOT NULL "
            "AND fixed_amount_minor > 0 AND percentage_bps IS NULL) "
            "OR "
            "(method = 'percentage' AND percentage_bps IS NOT NULL "
            "AND percentage_bps >= 1 AND percentage_bps <= 10000 "
            "AND fixed_amount_minor IS NULL)",
            name="ck_split_rules_method_value_consistent",
        ),
        CheckConstraint(
            "priority >= 1 AND priority <= 10",
            name="ck_split_rules_priority_range",
        ),
        CheckConstraint(
            in_values("status", SplitRuleStatus),
            name="ck_split_rules_status_valid",
        ),
        Index("ix_split_rules_user_status_priority", "user_id", "status", "priority"),
        Index(
            "uq_split_rules_wallet_active",
            "wallet_id",
            unique=True,
            postgresql_where=text("wallet_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_split_rules_beneficiary_active",
            "beneficiary_id",
            unique=True,
            postgresql_where=text("beneficiary_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("wallets.id", ondelete="RESTRICT"), nullable=True
    )
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="RESTRICT"), nullable=True
    )
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    fixed_amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    percentage_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        default=SplitRuleStatus.DRAFT.value,
        server_default=text(f"'{SplitRuleStatus.DRAFT.value}'"),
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
