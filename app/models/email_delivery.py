import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.db_utils import in_values


class EmailEventType(StrEnum):
    KYC_RESULT = "kyc_result"
    SALARY_RECEIVED = "salary_received"
    DISBURSEMENT_RECEIPT = "disbursement_receipt"
    TRANSFER_FAILED = "transfer_failed"
    MONTHLY_SUMMARY = "monthly_summary"


class EmailDeliveryStatus(StrEnum):
    SENT = "sent"
    FAILED = "failed"


class EmailDelivery(Base):
    __tablename__ = "email_deliveries"
    __table_args__ = (
        CheckConstraint(
            in_values("event_type", EmailEventType),
            name="ck_email_deliveries_event_type_valid",
        ),
        CheckConstraint(
            in_values("status", EmailDeliveryStatus),
            name="ck_email_deliveries_status_valid",
        ),
        CheckConstraint(
            "length(trim(dedupe_key)) > 0",
            name="ck_email_deliveries_dedupe_key_nonempty",
        ),
        CheckConstraint(
            "length(trim(recipient_email)) > 0",
            name="ck_email_deliveries_recipient_nonempty",
        ),
        Index("ix_email_deliveries_user_created", "user_id", "created_at"),
        Index("ix_email_deliveries_event_type", "event_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    recipient_email: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="resend", nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
