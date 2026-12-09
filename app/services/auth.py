import html
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import (
    create_access_token,
    generate_otp_code,
    generate_token,
    hash_password,
    hash_token,
    verify_otp_code,
    verify_password,
)
from app.models.audit_log import AuditActorType
from app.models.auth_token import AuthToken, TokenType
from app.models.user import User
from app.ports.email import EmailDeliveryError, EmailMessage, EmailProvider
from app.schemas.auth import (
    AuthUserResponse,
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from app.services.audit import log_audit, log_security_event

logger = logging.getLogger(__name__)

TOKEN_RESEND_COOLDOWN_SECONDS = 60
MAX_OTP_ATTEMPTS = 5
_DUMMY_PASSWORD_HASH = hash_password("paysplit-dummy-timing-guard-Pass1")


def _invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid email or password.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _send_email_task(email_provider: EmailProvider, message: EmailMessage) -> None:
    for attempt in range(2):
        try:
            email_provider.send(message)
            return
        except EmailDeliveryError as exc:
            if attempt == 0 and exc.retryable:
                time.sleep(0.5)
                continue
            logger.exception("Email delivery failed (retryable=%s)", exc.retryable)
            return


def _build_verification_email(
    user: User, otp_code: str, token_id: UUID
) -> EmailMessage:
    safe_name = html.escape(user.first_name)
    expires_min = settings.EMAIL_VERIFICATION_EXPIRE_MINUTES

    return EmailMessage(
        to=user.email,
        subject="Your PaySplit verification code",
        html=(
            f"<p>Hi {safe_name},</p>"
            "<p>Welcome to PaySplit. Enter this 6-digit code in your app to verify your email address:</p>"
            f"<p><strong style='font-size:24px;letter-spacing:4px'>{html.escape(otp_code)}</strong></p>"
            f"<p>This code expires in {expires_min} minutes.</p>"
        ),
        text=(
            f"Hi {user.first_name},\n\n"
            f"Your PaySplit email verification code is: {otp_code}\n\n"
            f"Expires in {expires_min} minutes."
        ),
        idempotency_key=f"verify-email-{token_id}",
    )


def _build_password_reset_email(
    user: User, otp_code: str, token_id: UUID
) -> EmailMessage:
    safe_name = html.escape(user.first_name)
    expires_min = settings.PASSWORD_RESET_EXPIRE_MINUTES

    return EmailMessage(
        to=user.email,
        subject="Your PaySplit password reset code",
        html=(
            f"<p>Hi {safe_name},</p>"
            "<p>Enter this 6-digit code in your app to reset your PaySplit password:</p>"
            f"<p><strong style='font-size:24px;letter-spacing:4px'>{html.escape(otp_code)}</strong></p>"
            f"<p>This code expires in {expires_min} minutes. If you did not request this, ignore this email.</p>"
        ),
        text=(
            f"Hi {user.first_name},\n\n"
            f"Your PaySplit password reset code is: {otp_code}\n\n"
            f"Expires in {expires_min} minutes."
        ),
        idempotency_key=f"password-reset-{token_id}",
    )


def _create_otp_token_row(
    db: Session,
    *,
    user_id: UUID,
    token_type: TokenType,
    expires_at: datetime,
) -> tuple[AuthToken, str]:
    token_id = uuid.uuid4()
    otp_code, code_hash = generate_otp_code(token_id)
    row = AuthToken(
        id=token_id,
        user_id=user_id,
        token_type=token_type.value,
        token_hash=code_hash,
        expires_at=expires_at,
    )
    db.add(row)
    return row, otp_code


def _consume_otp_code(
    db: Session,
    *,
    user: User,
    token_type: TokenType,
    submitted_code: str,
    error_detail: str,
    now: datetime,
    ip_address: str | None = None,
) -> AuthToken:
    token_row = db.scalar(
        select(AuthToken)
        .where(
            AuthToken.user_id == user.id,
            AuthToken.token_type == token_type.value,
            AuthToken.used_at.is_(None),
        )
        .order_by(AuthToken.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if token_row is None or not token_row.is_usable:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_detail,
        )

    if not verify_otp_code(
        token_id=token_row.id,
        code=submitted_code,
        expected_hash=token_row.token_hash,
    ):
        token_row.attempts += 1
        if token_row.attempts >= MAX_OTP_ATTEMPTS:
            token_row.used_at = now
            log_audit(
                db,
                actor_type=user.role,
                actor_id=user.id,
                action="auth.otp_burned",
                entity_type="user",
                entity_id=user.id,
                ip_address=ip_address,
                details={"token_type": token_type.value},
            )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_detail,
        )

    token_row.used_at = now
    return token_row


def _revoke_unused_tokens(
    db: Session, *, user_id: UUID, token_types: list[TokenType], now: datetime
) -> None:
    db.execute(
        update(AuthToken)
        .where(
            AuthToken.user_id == user_id,
            AuthToken.token_type.in_([t.value for t in token_types]),
            AuthToken.used_at.is_(None),
        )
        .values(used_at=now)
    )


def _within_cooldown(db: Session, *, user_id: UUID, token_type: TokenType) -> bool:
    cutoff = datetime.now(UTC) - timedelta(seconds=TOKEN_RESEND_COOLDOWN_SECONDS)
    recent = db.scalar(
        select(AuthToken.id)
        .where(
            AuthToken.user_id == user_id,
            AuthToken.token_type == token_type.value,
            AuthToken.created_at >= cutoff,
        )
        .limit(1)
    )
    return recent is not None


def _issue_token_pair(db: Session, user: User, now: datetime) -> TokenResponse:
    access_token = create_access_token(user_id=user.id, role=user.role)
    raw_refresh, refresh_hash = generate_token()
    refresh_row = AuthToken(
        user_id=user.id,
        token_type=TokenType.REFRESH.value,
        token_hash=refresh_hash,
        expires_at=now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(refresh_row)
    return TokenResponse(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        user=AuthUserResponse.model_validate(user),
    )


def register_user(
    db: Session,
    payload: RegisterRequest,
    *,
    ip_address: str | None,
    background_tasks: BackgroundTasks,
    email_provider: EmailProvider,
) -> User:
    existing = db.scalar(select(User.id).where(User.email == payload.email))
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    now = datetime.now(UTC)
    user = User(
        email=payload.email,
        hashed_password=hash_password(payload.password),
        first_name=payload.first_name,
        last_name=payload.last_name,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        ) from None

    verify_token, otp_code = _create_otp_token_row(
        db,
        user_id=user.id,
        token_type=TokenType.EMAIL_VERIFICATION,
        expires_at=now + timedelta(minutes=settings.EMAIL_VERIFICATION_EXPIRE_MINUTES),
    )
    db.flush()

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="auth.registered",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(user)

    message = _build_verification_email(user, otp_code, verify_token.id)
    background_tasks.add_task(_send_email_task, email_provider, message)
    return user


def verify_email(
    db: Session,
    payload: VerifyEmailRequest,
    *,
    ip_address: str | None,
) -> User:
    error_detail = "Invalid or expired email verification code."
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_detail,
        )

    now = datetime.now(UTC)
    _consume_otp_code(
        db,
        user=user,
        token_type=TokenType.EMAIL_VERIFICATION,
        submitted_code=payload.code,
        error_detail=error_detail,
        now=now,
        ip_address=ip_address,
    )
    _revoke_unused_tokens(
        db,
        user_id=user.id,
        token_types=[TokenType.EMAIL_VERIFICATION],
        now=now,
    )
    if user.email_verified_at is None:
        user.email_verified_at = now

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="auth.email_verified",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(user)
    return user


def resend_verification_email(
    db: Session,
    email: str,
    *,
    ip_address: str | None,
    background_tasks: BackgroundTasks,
    email_provider: EmailProvider,
) -> None:
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active or user.is_email_verified:
        return

    # Silent return (no 429) so the response never reveals that an unverified
    # account exists for this email; same approach as request_password_reset.
    if _within_cooldown(
        db, user_id=user.id, token_type=TokenType.EMAIL_VERIFICATION
    ):
        return

    now = datetime.now(UTC)
    _revoke_unused_tokens(
        db,
        user_id=user.id,
        token_types=[TokenType.EMAIL_VERIFICATION],
        now=now,
    )
    verify_token, otp_code = _create_otp_token_row(
        db,
        user_id=user.id,
        token_type=TokenType.EMAIL_VERIFICATION,
        expires_at=now + timedelta(minutes=settings.EMAIL_VERIFICATION_EXPIRE_MINUTES),
    )
    db.flush()

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="auth.verification_resent",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()

    message = _build_verification_email(user, otp_code, verify_token.id)
    background_tasks.add_task(_send_email_task, email_provider, message)


def login_user(
    db: Session,
    payload: LoginRequest,
    *,
    ip_address: str | None,
    require_admin_role: bool = False,
) -> TokenResponse:
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None:
        verify_password(payload.password, _DUMMY_PASSWORD_HASH)
        log_security_event(
            actor_type=AuditActorType.ANONYMOUS,
            action="auth.login_failed",
            ip_address=ip_address,
            details={"reason": "unknown_email"},
        )
        raise _invalid_credentials()

    if not verify_password(payload.password, user.hashed_password):
        log_security_event(
            actor_type=user.role,
            actor_id=user.id,
            action="auth.login_failed",
            entity_type="user",
            entity_id=user.id,
            ip_address=ip_address,
            details={"reason": "bad_password"},
        )
        raise _invalid_credentials()

    if not user.is_active:
        log_security_event(
            actor_type=user.role,
            actor_id=user.id,
            action="auth.login_failed",
            entity_type="user",
            entity_id=user.id,
            ip_address=ip_address,
            details={"reason": "inactive_account"},
        )
        raise _invalid_credentials()

    if not user.is_email_verified:
        log_security_event(
            actor_type=user.role,
            actor_id=user.id,
            action="auth.login_failed",
            entity_type="user",
            entity_id=user.id,
            ip_address=ip_address,
            details={"reason": "email_unverified"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before logging in.",
        )

    if require_admin_role and not user.is_admin:
        log_security_event(
            actor_type=user.role,
            actor_id=user.id,
            action="admin.login_denied",
            entity_type="user",
            entity_id=user.id,
            ip_address=ip_address,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )

    now = datetime.now(UTC)
    token_response = _issue_token_pair(db, user, now)
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="admin.login_succeeded" if require_admin_role else "auth.login_succeeded",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()
    return token_response


def refresh_session(
    db: Session,
    raw_refresh_token: str,
    *,
    ip_address: str | None,
) -> TokenResponse:
    now = datetime.now(UTC)
    token_row = db.scalar(
        select(AuthToken)
        .where(
            AuthToken.token_hash == hash_token(raw_refresh_token),
            AuthToken.token_type == TokenType.REFRESH.value,
        )
        .with_for_update()
    )
    if token_row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if token_row.used_at is not None:
        _revoke_unused_tokens(
            db,
            user_id=token_row.user_id,
            token_types=[TokenType.REFRESH],
            now=now,
        )
        compromised_user = db.get(User, token_row.user_id)
        log_audit(
            db,
            actor_type=(
                compromised_user.role if compromised_user else AuditActorType.CUSTOMER
            ),
            actor_id=token_row.user_id,
            action="auth.refresh_token_reuse_detected",
            entity_type="user",
            entity_id=token_row.user_id,
            ip_address=ip_address,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if token_row.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.get(User, token_row.user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_row.used_at = now
    token_response = _issue_token_pair(db, user, now)
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="auth.token_refreshed",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()
    return token_response


def logout_session(
    db: Session,
    raw_refresh_token: str,
    *,
    ip_address: str | None,
) -> None:
    token_row = db.scalar(
        select(AuthToken)
        .where(
            AuthToken.token_hash == hash_token(raw_refresh_token),
            AuthToken.token_type == TokenType.REFRESH.value,
        )
        .with_for_update()
    )
    if token_row is None or token_row.used_at is not None:
        return

    user_id = token_row.user_id
    user = db.get(User, user_id)
    db.delete(token_row)
    log_audit(
        db,
        actor_type=user.role if user else AuditActorType.CUSTOMER,
        actor_id=user_id,
        action="auth.logout",
        entity_type="user",
        entity_id=user_id,
        ip_address=ip_address,
    )
    db.commit()


def request_password_reset(
    db: Session,
    payload: ForgotPasswordRequest,
    *,
    ip_address: str | None,
    background_tasks: BackgroundTasks,
    email_provider: EmailProvider,
) -> None:
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None or not user.is_active:
        return

    if _within_cooldown(db, user_id=user.id, token_type=TokenType.PASSWORD_RESET):
        return

    now = datetime.now(UTC)
    _revoke_unused_tokens(
        db,
        user_id=user.id,
        token_types=[TokenType.PASSWORD_RESET],
        now=now,
    )
    reset_token, otp_code = _create_otp_token_row(
        db,
        user_id=user.id,
        token_type=TokenType.PASSWORD_RESET,
        expires_at=now + timedelta(minutes=settings.PASSWORD_RESET_EXPIRE_MINUTES),
    )
    db.flush()

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="auth.password_reset_requested",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()

    message = _build_password_reset_email(user, otp_code, reset_token.id)
    background_tasks.add_task(_send_email_task, email_provider, message)


def reset_password(
    db: Session,
    payload: ResetPasswordRequest,
    *,
    ip_address: str | None,
) -> None:
    error_detail = "Invalid or expired password reset code."
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error_detail,
        )

    now = datetime.now(UTC)
    _consume_otp_code(
        db,
        user=user,
        token_type=TokenType.PASSWORD_RESET,
        submitted_code=payload.code,
        error_detail=error_detail,
        now=now,
        ip_address=ip_address,
    )
    user.hashed_password = hash_password(payload.password)
    _revoke_unused_tokens(
        db,
        user_id=user.id,
        token_types=[TokenType.PASSWORD_RESET, TokenType.REFRESH],
        now=now,
    )

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="auth.password_reset_completed",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
    )
    db.commit()
