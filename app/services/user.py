import calendar
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.limits import get_tier_limits
from app.models.user import KycStatus, User
from app.schemas.user import (
    COUNTRY_CURRENCY_DEFAULTS,
    OnboardingNextStep,
    ProfileSetupRequest,
    ProfileUpdateRequest,
    SalaryDayRequest,
    TierLimitsResponse,
    UserProfileResponse,
    normalize_and_validate_phone,
)
from app.services.audit import log_audit


def _clamped_month_date(year: int, month: int, day: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def compute_next_expected_salary_date(
    expected_salary_day: int | None,
    *,
    tz_name: str = "Africa/Lagos",
    reference_now: datetime | None = None,
) -> date | None:
    if expected_salary_day is None:
        return None

    now = reference_now or datetime.now(UTC)
    local_today = now.astimezone(ZoneInfo(tz_name)).date()
    candidate = _clamped_month_date(
        local_today.year, local_today.month, expected_salary_day
    )
    if candidate >= local_today:
        return candidate

    if local_today.month == 12:
        return _clamped_month_date(local_today.year + 1, 1, expected_salary_day)
    return _clamped_month_date(
        local_today.year, local_today.month + 1, expected_salary_day
    )


def build_user_profile_response(
    user: User, *, reference_now: datetime | None = None
) -> UserProfileResponse:
    is_profile_complete = bool(user.country and user.phone_number)
    if not user.is_email_verified:
        next_step = OnboardingNextStep.VERIFY_EMAIL
    elif not is_profile_complete:
        next_step = OnboardingNextStep.COMPLETE_PROFILE
    elif not user.is_kyc_verified:
        next_step = OnboardingNextStep.COMPLETE_KYC
    elif user.expected_salary_day is None:
        next_step = OnboardingNextStep.SET_EXPECTED_SALARY_DAY
    else:
        next_step = OnboardingNextStep.NONE

    next_salary_date = compute_next_expected_salary_date(
        user.expected_salary_day,
        tz_name=user.timezone,
        reference_now=reference_now,
    )
    limits = get_tier_limits(user.kyc_tier)

    return UserProfileResponse(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        role=user.role,
        country=user.country,
        phone_number=user.phone_number,
        currency=user.currency,
        timezone=user.timezone,
        expected_salary_day=user.expected_salary_day,
        next_expected_salary_date=next_salary_date,
        next_expected_split_date=next_salary_date,
        is_email_verified=user.is_email_verified,
        is_profile_complete=is_profile_complete,
        is_kyc_verified=user.is_kyc_verified,
        kyc_status=user.kyc_status,
        kyc_tier=user.kyc_tier,
        next_onboarding_step=next_step,
        limits=TierLimitsResponse.model_validate(limits),
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


def setup_profile(
    db: Session,
    user: User,
    payload: ProfileSetupRequest,
    *,
    ip_address: str | None,
) -> UserProfileResponse:
    if (
        user.kyc_status != KycStatus.NOT_STARTED.value
        and user.country
        and payload.country != user.country
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Country cannot be changed once KYC has started.",
        )

    changed_fields: list[str] = []
    if user.country != payload.country:
        user.country = payload.country
        user.currency = COUNTRY_CURRENCY_DEFAULTS.get(payload.country, user.currency)
        changed_fields.append("country")

    if user.phone_number != payload.phone_number:
        user.phone_number = payload.phone_number
        changed_fields.append("phone_number")

    if payload.first_name is not None and user.first_name != payload.first_name:
        user.first_name = payload.first_name
        changed_fields.append("first_name")

    if payload.last_name is not None and user.last_name != payload.last_name:
        user.last_name = payload.last_name
        changed_fields.append("last_name")

    if payload.timezone is not None and user.timezone != payload.timezone:
        user.timezone = payload.timezone
        changed_fields.append("timezone")

    if (
        payload.expected_salary_day is not None
        and user.expected_salary_day != payload.expected_salary_day
    ):
        user.expected_salary_day = payload.expected_salary_day
        changed_fields.append("expected_salary_day")

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="profile.setup_completed",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
        details={"country": user.country, "changed_fields": changed_fields},
    )
    db.commit()
    db.refresh(user)
    return build_user_profile_response(user)


def update_profile(
    db: Session,
    user: User,
    payload: ProfileUpdateRequest,
    *,
    ip_address: str | None,
) -> UserProfileResponse:
    target_country = payload.country or user.country
    if (
        payload.country is not None
        and user.kyc_status != KycStatus.NOT_STARTED.value
        and payload.country != user.country
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Country cannot be changed once KYC has started.",
        )

    normalized_phone: str | None = None
    if payload.phone_number is not None or payload.country is not None:
        if not target_country:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Country is required when setting a phone number.",
            )
        raw_phone = payload.phone_number if payload.phone_number is not None else user.phone_number
        if not raw_phone:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Phone number is required when updating country.",
            )
        try:
            normalized_phone = normalize_and_validate_phone(target_country, raw_phone)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from None

    changed_fields: list[str] = []
    if payload.country is not None and user.country != payload.country:
        user.country = payload.country
        user.currency = COUNTRY_CURRENCY_DEFAULTS.get(payload.country, user.currency)
        changed_fields.append("country")

    if normalized_phone is not None and user.phone_number != normalized_phone:
        user.phone_number = normalized_phone
        changed_fields.append("phone_number")

    if payload.first_name is not None and user.first_name != payload.first_name:
        user.first_name = payload.first_name
        changed_fields.append("first_name")

    if payload.last_name is not None and user.last_name != payload.last_name:
        user.last_name = payload.last_name
        changed_fields.append("last_name")

    if payload.timezone is not None and user.timezone != payload.timezone:
        user.timezone = payload.timezone
        changed_fields.append("timezone")

    if "expected_salary_day" in payload.model_fields_set:
        if user.expected_salary_day != payload.expected_salary_day:
            user.expected_salary_day = payload.expected_salary_day
            changed_fields.append("expected_salary_day")

    if changed_fields:
        log_audit(
            db,
            actor_type=user.role,
            actor_id=user.id,
            action="profile.updated",
            entity_type="user",
            entity_id=user.id,
            ip_address=ip_address,
            details={"changed_fields": changed_fields},
        )
        db.commit()
        db.refresh(user)

    return build_user_profile_response(user)


def set_expected_salary_day(
    db: Session,
    user: User,
    payload: SalaryDayRequest,
    *,
    ip_address: str | None,
) -> UserProfileResponse:
    previous_day = user.expected_salary_day
    user.expected_salary_day = payload.expected_salary_day

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="profile.salary_day_updated",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
        details={
            "previous_day": previous_day,
            "expected_salary_day": payload.expected_salary_day,
        },
    )
    db.commit()
    db.refresh(user)
    return build_user_profile_response(user)
