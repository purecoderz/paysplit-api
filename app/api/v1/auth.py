from fastapi import APIRouter, BackgroundTasks, Depends, Request, status

from app.api.deps import CurrentUser, DbSession, EmailProviderDep
from app.core.rate_limit import rate_limit
from app.schemas.auth import (
    AuthUserResponse,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    MessageResponse,
    RefreshTokenRequest,
    RegisterRequest,
    RegisterResponse,
    ResendVerificationRequest,
    ResetPasswordRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from app.services import auth as auth_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/auth", tags=["Auth"])


@router.post(
    "/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("auth.register", max_requests=5, window_seconds=60))],
)
def register(
    payload: RegisterRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DbSession,
    email_provider: EmailProviderDep,
) -> RegisterResponse:
    user = auth_service.register_user(
        db,
        payload,
        ip_address=get_client_ip(request),
        background_tasks=background_tasks,
        email_provider=email_provider,
    )
    return RegisterResponse(
        message="Account created. Enter the 6-digit code sent to your email to verify your address.",
        user=AuthUserResponse.model_validate(user),
    )


@router.post(
    "/verify-email",
    response_model=RegisterResponse,
    dependencies=[Depends(rate_limit("auth.verify_email", max_requests=10, window_seconds=60))],
)
def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    db: DbSession,
) -> RegisterResponse:
    user = auth_service.verify_email(
        db,
        payload,
        ip_address=get_client_ip(request),
    )
    return RegisterResponse(
        message="Email verified successfully.",
        user=AuthUserResponse.model_validate(user),
    )


@router.post(
    "/resend-verification",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit("auth.resend_verification", max_requests=5, window_seconds=60))],
)
def resend_verification(
    payload: ResendVerificationRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DbSession,
    email_provider: EmailProviderDep,
) -> MessageResponse:
    auth_service.resend_verification_email(
        db,
        payload.email,
        ip_address=get_client_ip(request),
        background_tasks=background_tasks,
        email_provider=email_provider,
    )
    return MessageResponse(
        message="If an unverified account exists for that email, a verification code has been sent."
    )


@router.post(
    "/login",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit("auth.login", max_requests=10, window_seconds=60))],
)
def login(
    payload: LoginRequest,
    request: Request,
    db: DbSession,
) -> TokenResponse:
    return auth_service.login_user(
        db,
        payload,
        ip_address=get_client_ip(request),
    )


@router.post(
    "/refresh",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit("auth.refresh", max_requests=20, window_seconds=60))],
)
def refresh_tokens(
    payload: RefreshTokenRequest,
    request: Request,
    db: DbSession,
) -> TokenResponse:
    return auth_service.refresh_session(
        db,
        payload.refresh_token,
        ip_address=get_client_ip(request),
    )


@router.post(
    "/logout",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit("auth.logout", max_requests=20, window_seconds=60))],
)
def logout(
    payload: LogoutRequest,
    request: Request,
    db: DbSession,
) -> MessageResponse:
    auth_service.logout_session(
        db,
        payload.refresh_token,
        ip_address=get_client_ip(request),
    )
    return MessageResponse(message="Logged out successfully.")


@router.post(
    "/forgot-password",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit("auth.forgot_password", max_requests=5, window_seconds=60))],
)
def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DbSession,
    email_provider: EmailProviderDep,
) -> MessageResponse:
    auth_service.request_password_reset(
        db,
        payload,
        ip_address=get_client_ip(request),
        background_tasks=background_tasks,
        email_provider=email_provider,
    )
    return MessageResponse(
        message="If an account exists for that email, a password reset code has been sent."
    )


@router.post(
    "/reset-password",
    response_model=MessageResponse,
    dependencies=[Depends(rate_limit("auth.reset_password", max_requests=10, window_seconds=60))],
)
def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
    db: DbSession,
) -> MessageResponse:
    auth_service.reset_password(
        db,
        payload,
        ip_address=get_client_ip(request),
    )
    return MessageResponse(
        message="Password has been reset successfully. Please sign in again."
    )


@router.get("/me", response_model=AuthUserResponse)
def get_me(current_user: CurrentUser) -> AuthUserResponse:
    return AuthUserResponse.model_validate(current_user)
