import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.db_utils import in_values
from app.models.user import KycStatus


class KycIdType(StrEnum):
    BVN = "bvn"
    NIN = "nin"


class KycStageStatus(StrEnum):
    NOT_STARTED = "not_started"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class KycVerification(Base):
    __tablename__ = "kyc_verifications"
    __table_args__ = (
        CheckConstraint(
            in_values("id_type", KycIdType), name="ck_kyc_verifications_id_type_valid"
        ),
        CheckConstraint(
            in_values("identity_status", KycStageStatus),
            name="ck_kyc_verifications_identity_status_valid",
        ),
        CheckConstraint(
            in_values("liveness_status", KycStageStatus),
            name="ck_kyc_verifications_liveness_status_valid",
        ),
        CheckConstraint(
            in_values("overall_status", KycStatus),
            name="ck_kyc_verifications_overall_status_valid",
        ),
        CheckConstraint(
            "length(id_number_hash) = 64",
            name="ck_kyc_verifications_id_hash_len",
        ),
        CheckConstraint(
            "liveness_score IS NULL OR (liveness_score >= 0 AND liveness_score <= 100)",
            name="ck_kyc_verifications_liveness_score_range",
        ),
        CheckConstraint(
            "attempt_count >= 1",
            name="ck_kyc_verifications_attempt_count_pos",
        ),
        CheckConstraint(
            "overall_status <> 'approved' "
            "OR (identity_status = 'approved' AND liveness_status = 'approved')",
            name="ck_kyc_verifications_approved_requires_both_stages",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    id_type: Mapped[str] = mapped_column(String(20), nullable=False)

    # Raw BVN/NIN is never stored: only masked display string and keyed HMAC-SHA256 digest.
    id_number_masked: Mapped[str] = mapped_column(String(32), nullable=False)
    id_number_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)

    identity_status: Mapped[str] = mapped_column(
        String(20),
        default=KycStageStatus.NOT_STARTED.value,
        server_default=text(f"'{KycStageStatus.NOT_STARTED.value}'"),
        nullable=False,
    )
    liveness_status: Mapped[str] = mapped_column(
        String(20),
        default=KycStageStatus.NOT_STARTED.value,
        server_default=text(f"'{KycStageStatus.NOT_STARTED.value}'"),
        nullable=False,
    )
    overall_status: Mapped[str] = mapped_column(
        String(30),
        default=KycStatus.NOT_STARTED.value,
        server_default=text(f"'{KycStatus.NOT_STARTED.value}'"),
        nullable=False,
    )

    liveness_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_reference: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True
    )
    verified_first_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    verified_last_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    attempt_count: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
    identity_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    liveness_verified_at: Mapped[datetime | None] = mapped_column(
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
