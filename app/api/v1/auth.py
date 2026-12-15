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
    summary="Register a new customer account",
    description="Creates an unverified customer account and sends a 6-digit email verification code.",
    response_description="Account created, verification code sent",
    responses={
        409: {"description": "An account with this email already exists"},
        429: {"description": "Rate limit exceeded (5 requests / 60s per IP)"},
    },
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
    summary="Verify email address with 6-digit OTP",
    description="Verifies a customer's email address using the 6-digit code sent via email. Codes expire after 60 minutes and burn after 5 wrong attempts.",
    response_description="Email verified successfully",
    responses={
        400: {"description": "Invalid, expired, or burned verification code"},
        429: {"description": "Rate limit exceeded (10 requests / 60s per IP)"},
    },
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
    summary="Resend email verification OTP",
    description="Non-enumerating endpoint that sends a new 6-digit verification code if an unverified account exists and the 60-second cooldown has elapsed.",
    response_description="Generic confirmation returned (non-enumerating)",
    responses={
        429: {"description": "Rate limit exceeded (5 requests / 60s per IP)"},
    },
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
    summary="Sign in and issue access and refresh tokens",
    description="Authenticates a verified user and returns a 30-minute access JWT, a single-use rotating 7-day refresh token, and onboarding state.",
    response_description="Authenticated; access and refresh tokens issued",
    responses={
        401: {"description": "Invalid email or password, or deactivated account"},
        403: {"description": "Email address has not been verified yet"},
        429: {"description": "Rate limit exceeded (10 requests / 60s per IP)"},
    },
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
    summary="Rotate refresh token and issue a new token pair",
    description="Exchanges a valid single-use refresh token for a new access JWT and refresh token. Replaying an already-rotated token triggers theft detection and revokes all active sessions.",
    response_description="Tokens rotated successfully",
    responses={
        401: {"description": "Invalid, expired, or replayed refresh token"},
        429: {"description": "Rate limit exceeded (20 requests / 60s per IP)"},
    },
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
    summary="Log out current session",
    description="Revokes the submitted refresh token without signing out concurrent sessions on other devices.",
    response_description="Logged out successfully",
    responses={
        429: {"description": "Rate limit exceeded (20 requests / 60s per IP)"},
    },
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
    summary="Request password reset OTP",
    description="Non-enumerating endpoint that sends a 6-digit password reset code if an active account exists and the 60-second cooldown has elapsed.",
    response_description="Generic confirmation returned (non-enumerating)",
    responses={
        429: {"description": "Rate limit exceeded (5 requests / 60s per IP)"},
    },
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
    summary="Reset password with 6-digit OTP",
    description="Updates the user's password using a valid 6-digit reset code and revokes all active refresh tokens.",
    response_description="Password reset successfully; active sessions revoked",
    responses={
        400: {"description": "Invalid, expired, or burned password reset code"},
        429: {"description": "Rate limit exceeded (10 requests / 60s per IP)"},
    },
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


@router.get(
    "/me",
    response_model=AuthUserResponse,
    summary="Get current authenticated user",
    description="Returns core identity, email verification, and KYC status for the bearer access token.",
    response_description="Authenticated user summary",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
    },
)
def get_me(current_user: CurrentUser) -> AuthUserResponse:
    return AuthUserResponse.model_validate(current_user)
