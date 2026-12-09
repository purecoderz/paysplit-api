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


@router.get("/me", response_model=UserProfileResponse)
def get_my_profile(current_user: VerifiedEmailUser) -> UserProfileResponse:
    return user_service.build_user_profile_response(current_user)


@router.put("/me/profile", response_model=UserProfileResponse)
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


@router.patch("/me/profile", response_model=UserProfileResponse)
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


@router.put("/me/salary-day", response_model=UserProfileResponse)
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
