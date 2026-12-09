from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import InvalidTokenError
from sqlalchemy.orm import Session

from app.adapters.email_resend import ResendEmailProvider
from app.adapters.payments_paystack import PaystackPaymentProvider
from app.adapters.router import get_verification_provider
from app.core.database import get_db
from app.core.rate_limit import rate_limiter
from app.core.security import decode_access_token
from app.models.user import User
from app.ports.email import EmailProvider
from app.ports.payments import PaymentProvider
from app.ports.verification import VerificationProvider
from app.services.audit import get_client_ip, log_security_event

bearer_scheme = HTTPBearer(auto_error=False)

DbSession = Annotated[Session, Depends(get_db)]
VerificationProviderResolver = Callable[[str], VerificationProvider]


def get_email_provider() -> EmailProvider:
    return ResendEmailProvider()


def get_kyc_provider_resolver() -> VerificationProviderResolver:
    return get_verification_provider


def get_payment_provider() -> PaymentProvider:
    return PaystackPaymentProvider()


EmailProviderDep = Annotated[EmailProvider, Depends(get_email_provider)]
KycProviderResolverDep = Annotated[
    VerificationProviderResolver, Depends(get_kyc_provider_resolver)
]
PaymentProviderDep = Annotated[PaymentProvider, Depends(get_payment_provider)]

def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired authentication credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: DbSession,
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()

    try:
        payload = decode_access_token(credentials.credentials)
        sub = payload["sub"]
        if not isinstance(sub, str):
            raise TypeError("Token subject must be a string")
        user_id = UUID(sub)
    except (InvalidTokenError, ValueError, TypeError, KeyError):
        raise _unauthorized()

    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise _unauthorized()

    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_email_verified(current_user: CurrentUser) -> User:
    if not current_user.is_email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email verification required. Verify your email address to continue.",
        )
    return current_user


VerifiedEmailUser = Annotated[User, Depends(require_email_verified)]


def require_kyc_approved(current_user: VerifiedEmailUser) -> User:
    if not current_user.is_kyc_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "KYC approval required. Complete identity and liveness verification "
                "to unlock financial actions."
            ),
        )
    return current_user


def user_rate_limit(
    scope: str, *, max_requests: int, window_seconds: int = 60
) -> Callable[[User], None]:
    """Rate-limit an authenticated route per user (not per IP).

    Many mobile networks put lots of users behind one shared address, so a
    per-IP limit could lock a user out because of strangers. Public routes
    (no user yet) keep using the per-IP `rate_limit`.
    """

    def dependency(current_user: VerifiedEmailUser) -> None:
        rate_limiter.check(
            f"{scope}:user:{current_user.id}",
            max_requests=max_requests,
            window_seconds=window_seconds,
        )

    return dependency


KycApprovedUser = Annotated[User, Depends(require_kyc_approved)]
require_kyc_verified = require_kyc_approved
KycVerifiedUser = KycApprovedUser


def require_admin(request: Request, current_user: CurrentUser) -> User:
    if not current_user.is_admin:
        log_security_event(
            actor_type=current_user.role,
            actor_id=current_user.id,
            action="admin.access_denied",
            ip_address=get_client_ip(request),
            details={"method": request.method, "path": request.url.path},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )
    return current_user


AdminUser = Annotated[User, Depends(require_admin)]
