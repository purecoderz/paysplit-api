from fastapi import APIRouter, Request

from app.api.deps import DbSession, VerifiedEmailUser
from app.schemas.user import (
    ProfileSetupRequest,
    ProfileUpdateRequest,
    SalaryDayRequest,
    UserProfileResponse,
)
from app.services import user as user_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/users", tags=["Users & Profile"])


@router.get(
    "/me",
    response_model=UserProfileResponse,
    summary="Get profile, salary schedule, and tier limits",
    description="Returns full customer profile, next expected salary/split dates, next onboarding step, and current KYC tier disbursement limits.",
    response_description="Customer profile and tier limits",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def get_my_profile(current_user: VerifiedEmailUser) -> UserProfileResponse:
    return user_service.build_user_profile_response(current_user)


@router.put(
    "/me/profile",
    response_model=UserProfileResponse,
    summary="Complete initial profile setup",
    description="Sets country (`NG`) and normalizes phone number to E.164 (`+234...`), unlocking KYC verification.",
    response_description="Profile setup saved",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        409: {"description": "Country cannot be changed once KYC has started"},
    },
)
def setup_my_profile(
    payload: ProfileSetupRequest,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> UserProfileResponse:
    return user_service.setup_profile(
        db,
        current_user,
        payload,
        ip_address=get_client_ip(request),
    )


@router.patch(
    "/me/profile",
    response_model=UserProfileResponse,
    summary="Update profile fields",
    description="Partially updates name, phone number, timezone, or expected salary day.",
    response_description="Profile updated",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        409: {"description": "Country cannot be changed once KYC has started"},
    },
)
def update_my_profile(
    payload: ProfileUpdateRequest,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> UserProfileResponse:
    return user_service.update_profile(
        db,
        current_user,
        payload,
        ip_address=get_client_ip(request),
    )


@router.put(
    "/me/salary-day",
    response_model=UserProfileResponse,
    summary="Set expected monthly salary day",
    description="Sets expected payday (`1..31`; short months clamp to the last calendar day). Informational only—never triggers a split without confirmed salary funds.",
    response_description="Expected salary day updated",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def update_my_salary_day(
    payload: SalaryDayRequest,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> UserProfileResponse:
    return user_service.set_expected_salary_day(
        db,
        current_user,
        payload,
        ip_address=get_client_ip(request),
    )
