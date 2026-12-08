import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.database import Base


class UserRole(StrEnum):
    CUSTOMER = "customer"
    ADMIN = "admin"


class KycStatus(StrEnum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVERIFICATION_REQUIRED = "reverification_required"


def _in_values(column: str, enum_cls: type[StrEnum]) -> str:
    values = ", ".join(f"'{member.value}'" for member in enum_cls)
    return f"{column} IN ({values})"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="ck_users_email_lowercase"),
        CheckConstraint(_in_values("role", UserRole), name="ck_users_role_valid"),
        CheckConstraint(
            _in_values("kyc_status", KycStatus), name="ck_users_kyc_status_valid"
        ),
        CheckConstraint("kyc_tier >= 0", name="ck_users_kyc_tier_nonneg"),
        # Tier >= 1 iff KYC is approved; tier == 0 whenever KYC is not approved.
        CheckConstraint(
            "(kyc_status = 'approved' AND kyc_tier >= 1) "
            "OR (kyc_status <> 'approved' AND kyc_tier = 0)",
            name="ck_users_kyc_status_tier_consistent",
        ),
        CheckConstraint(
            "expected_salary_day IS NULL "
            "OR (expected_salary_day >= 1 AND expected_salary_day <= 31)",
            name="ck_users_expected_salary_day_range",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)

    role: Mapped[str] = mapped_column(
        String(20),
        default=UserRole.CUSTOMER.value,
        server_default=text(f"'{UserRole.CUSTOMER.value}'"),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    # Set when the email is verified; NULL means not verified.
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    phone_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    currency: Mapped[str] = mapped_column(
        String(3), default="NGN", server_default=text("'NGN'"), nullable=False
    )
    timezone: Mapped[str] = mapped_column(
        String(64),
        default="Africa/Lagos",
        server_default=text("'Africa/Lagos'"),
        nullable=False,
    )

    # Day of month (1-31). Months without that day use the last day of the month.
    expected_salary_day: Mapped[int | None] = mapped_column(Integer, nullable=True)

    kyc_status: Mapped[str] = mapped_column(
        String(30),
        default=KycStatus.NOT_STARTED.value,
        server_default=text(f"'{KycStatus.NOT_STARTED.value}'"),
        nullable=False,
    )
    # 0 = unverified (low limits), 1+ = verified tiers.
    kyc_tier: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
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

    @validates("email")
    def _normalize_email(self, _key: str, value: str) -> str:
        return value.strip().lower()

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_admin(self) -> bool:
        return self.role == UserRole.ADMIN.value

    @property
    def is_email_verified(self) -> bool:
        return self.email_verified_at is not None

    @property
    def is_kyc_verified(self) -> bool:
        return self.kyc_status == KycStatus.APPROVED.value and self.kyc_tier >= 1