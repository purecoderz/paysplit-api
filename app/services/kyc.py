from collections.abc import Callable
from datetime import UTC, datetime
import html
import logging
import time
from uuid import UUID

from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.router import UnsupportedKycRegionError
from app.core.rate_limit import rate_limiter
from app.core.security import hash_identifier, mask_identifier
from app.models.audit_log import AuditActorType
from app.models.kyc_verification import KycIdType, KycStageStatus, KycVerification
from app.models.user import KycStatus, User
from app.ports.email import EmailDeliveryError, EmailMessage, EmailProvider
from app.ports.verification import VerificationProvider, VerificationProviderError
from app.schemas.kyc import (
    KycNextStep,
    KycRequirementsResponse,
    KycStatusResponse,
    SubmitIdentityRequest,
    SubmitLivenessRequest,
)
from app.services.audit import log_audit

logger = logging.getLogger(__name__)

MAX_KYC_ATTEMPTS = 6
KYC_USER_MAX_REQUESTS = 5
KYC_USER_WINDOW_SECONDS = 60


def _enforce_user_throttle(user: User) -> None:
    # Called only once a request is about to hit the provider, so cheap
    # precondition failures (400/409) don't consume the budget.
    rate_limiter.check(
        f"kyc:user:{user.id}",
        max_requests=KYC_USER_MAX_REQUESTS,
        window_seconds=KYC_USER_WINDOW_SECONDS,
    )


def _enforce_attempt_cap(user: User, verification: KycVerification | None) -> None:
    if verification is None:
        return
    if user.kyc_status == KycStatus.REVERIFICATION_REQUIRED.value:
        verification.attempt_count = 0
        return
    if verification.attempt_count >= MAX_KYC_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Maximum KYC attempts reached. Please contact support.",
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
            logger.exception("KYC email delivery failed (retryable=%s)", exc.retryable)
            return


def derive_overall_kyc_status(
    *, identity_status: KycStageStatus | str, liveness_status: KycStageStatus | str
) -> KycStatus:
    identity = KycStageStatus(identity_status)
    liveness = KycStageStatus(liveness_status)

    if identity == KycStageStatus.REJECTED or liveness == KycStageStatus.REJECTED:
        return KycStatus.REJECTED
    if identity == KycStageStatus.APPROVED and liveness == KycStageStatus.APPROVED:
        return KycStatus.APPROVED
    if identity == KycStageStatus.PENDING or liveness == KycStageStatus.PENDING:
        return KycStatus.PENDING_REVIEW
    if identity == KycStageStatus.APPROVED and liveness == KycStageStatus.NOT_STARTED:
        return KycStatus.IN_PROGRESS
    return KycStatus.NOT_STARTED


def apply_kyc_result(
    db: Session,
    *,
    user: User,
    new_status: KycStatus | str,
    actor_type: AuditActorType | str,
    actor_id: UUID | None = None,
    verification: KycVerification | None = None,
    approved_tier: int = 1,
    reason: str | None = None,
    provider: str | None = None,
    provider_reference: str | None = None,
    ip_address: str | None = None,
) -> bool:
    resolved_status = KycStatus(new_status)
    if verification is None:
        verification = db.scalar(
            select(KycVerification).where(KycVerification.user_id == user.id)
        )

    if resolved_status == KycStatus.APPROVED:
        if approved_tier < 1:
            raise ValueError("approved_tier must be >= 1 when KYC is approved.")
        if verification is not None and (
            verification.identity_status != KycStageStatus.APPROVED.value
            or verification.liveness_status != KycStageStatus.APPROVED.value
        ):
            raise ValueError(
                "KYC cannot be approved until both identity and liveness stages are approved."
            )
        target_tier = approved_tier
    else:
        target_tier = 0

    if verification is not None:
        verification.overall_status = resolved_status.value
        verification.rejection_reason = (
            reason if resolved_status == KycStatus.REJECTED else None
        )

    previous_status = user.kyc_status
    previous_tier = user.kyc_tier
    if previous_status == resolved_status.value and previous_tier == target_tier:
        return False

    user.kyc_status = resolved_status.value
    user.kyc_tier = target_tier

    log_audit(
        db,
        actor_type=actor_type,
        actor_id=actor_id,
        action="kyc.status_changed",
        entity_type="user",
        entity_id=user.id,
        ip_address=ip_address,
        details={
            "previous_status": previous_status,
            "new_status": user.kyc_status,
            "previous_tier": previous_tier,
            "new_tier": user.kyc_tier,
            "provider": provider or (verification.provider if verification else None),
            "provider_reference": provider_reference
            or (verification.provider_reference if verification else None),
            "reason": reason,
        },
    )
    return True


def build_kyc_result_email(
    user: User,
    *,
    status: KycStatus,
    reason: str | None = None,
    event_key: str,
) -> EmailMessage:
    safe_name = html.escape(user.first_name)
    if status == KycStatus.APPROVED:
        subject = "Your PaySplit identity verification is approved"
        html_body = (
            f"<p>Hi {safe_name},</p>"
            "<p>Your identity and liveness verification has been <strong>approved</strong>.</p>"
            "<p>You can now provision your dedicated salary account and activate split rules.</p>"
        )
        text_body = (
            f"Hi {user.first_name},\n\n"
            "Your PaySplit identity and liveness verification has been approved.\n"
            "You can now provision your dedicated salary account and activate split rules."
        )
    else:
        safe_reason = html.escape(reason or "Verification check did not pass.")
        subject = "Action required: PaySplit identity verification update"
        html_body = (
            f"<p>Hi {safe_name},</p>"
            f"<p>Your identity verification was not approved: {safe_reason}</p>"
            "<p>Please review your details and retry verification in the app.</p>"
        )
        text_body = (
            f"Hi {user.first_name},\n\n"
            f"Your identity verification was not approved: {reason or 'Verification check did not pass.'}\n"
            "Please review your details and retry verification in the app."
        )

    return EmailMessage(
        to=user.email,
        subject=subject,
        html=html_body,
        text=text_body,
        idempotency_key=f"kyc-result-{event_key}",
    )


def _compute_next_kyc_step(
    user: User, verification: KycVerification | None
) -> KycNextStep:
    if not user.country or not user.phone_number:
        return KycNextStep.COMPLETE_PROFILE
    if user.is_kyc_verified:
        return KycNextStep.NONE
    if verification is None or user.kyc_status == KycStatus.REVERIFICATION_REQUIRED.value:
        return KycNextStep.SUBMIT_IDENTITY
    if verification.identity_status == KycStageStatus.REJECTED.value:
        return KycNextStep.RETRY_IDENTITY
    if verification.identity_status != KycStageStatus.APPROVED.value:
        return KycNextStep.SUBMIT_IDENTITY
    if verification.liveness_status == KycStageStatus.REJECTED.value:
        return KycNextStep.RETRY_LIVENESS
    return KycNextStep.SUBMIT_LIVENESS


def build_kyc_status_response(
    user: User, verification: KycVerification | None
) -> KycStatusResponse:
    return KycStatusResponse(
        kyc_status=KycStatus(user.kyc_status),
        kyc_tier=user.kyc_tier,
        is_kyc_verified=user.is_kyc_verified,
        country=user.country,
        provider=verification.provider if verification else None,
        id_type=KycIdType(verification.id_type) if verification else None,
        id_number_masked=verification.id_number_masked if verification else None,
        identity_status=(
            KycStageStatus(verification.identity_status)
            if verification
            else KycStageStatus.NOT_STARTED
        ),
        liveness_status=(
            KycStageStatus(verification.liveness_status)
            if verification
            else KycStageStatus.NOT_STARTED
        ),
        liveness_score=verification.liveness_score if verification else None,
        rejection_reason=verification.rejection_reason if verification else None,
        attempt_count=verification.attempt_count if verification else 0,
        next_step=_compute_next_kyc_step(user, verification),
        identity_verified_at=verification.identity_verified_at if verification else None,
        liveness_verified_at=verification.liveness_verified_at if verification else None,
    )


def get_kyc_requirements(user: User) -> KycRequirementsResponse:
    if not user.country or not user.phone_number:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Complete your profile (country and phone number) before starting KYC.",
        )
    if user.country != "NG":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"KYC is not yet configured for country '{user.country}'.",
        )
    return KycRequirementsResponse(
        country="NG",
        supported_id_types=[KycIdType.BVN, KycIdType.NIN],
        liveness_required=True,
    )


def get_kyc_status(db: Session, user: User) -> KycStatusResponse:
    verification = db.scalar(
        select(KycVerification).where(KycVerification.user_id == user.id)
    )
    return build_kyc_status_response(user, verification)


def _resolve_provider_or_raise(
    provider_resolver: Callable[[str], VerificationProvider], country: str
) -> VerificationProvider:
    try:
        return provider_resolver(country)
    except UnsupportedKycRegionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None


def submit_identity(
    db: Session,
    *,
    user: User,
    payload: SubmitIdentityRequest,
    provider_resolver: Callable[[str], VerificationProvider],
    background_tasks: BackgroundTasks,
    email_provider: EmailProvider,
    ip_address: str | None,
) -> KycStatusResponse:
    if not user.country or not user.phone_number:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Complete your profile (country and phone number) before starting KYC.",
        )
    if user.is_kyc_verified:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="KYC verification is already approved.",
        )

    existing = db.scalar(
        select(KycVerification)
        .where(KycVerification.user_id == user.id)
        .with_for_update()
    )
    if (
        existing is not None
        and existing.identity_status == KycStageStatus.APPROVED.value
        and user.kyc_status != KycStatus.REVERIFICATION_REQUIRED.value
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Identity check is already approved. Proceed to liveness verification.",
        )

    _enforce_attempt_cap(user, existing)
    _enforce_user_throttle(user)

    provider = _resolve_provider_or_raise(provider_resolver, user.country)
    try:
        result = provider.verify_identity(
            id_type=payload.id_type,
            id_number=payload.id_number,
            first_name=user.first_name,
            last_name=user.last_name,
        )
    except VerificationProviderError as exc:
        logger.warning("KYC identity provider error: %s", exc)
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE
                if exc.retryable
                else status.HTTP_502_BAD_GATEWAY
            ),
            detail="Identity verification provider is temporarily unavailable. Please try again.",
        ) from None

    now = datetime.now(UTC)
    masked = mask_identifier(payload.id_number)
    digest = hash_identifier(
        country=user.country, id_type=payload.id_type.value, raw_id=payload.id_number
    )
    duplicate_id_hash = (
        db.scalar(
            select(KycVerification.id)
            .where(
                KycVerification.id_number_hash == digest,
                KycVerification.user_id != user.id,
            )
            .limit(1)
        )
        is not None
    )

    if existing is None:
        verification = KycVerification(
            user_id=user.id,
            provider=result.provider,
            country=user.country,
            id_type=payload.id_type.value,
            id_number_masked=masked,
            id_number_hash=digest,
            identity_status=result.status.value,
            liveness_status=KycStageStatus.NOT_STARTED.value,
            overall_status=KycStatus.NOT_STARTED.value,
            provider_reference=result.provider_reference,
            verified_first_name=result.first_name,
            verified_last_name=result.last_name,
            attempt_count=1,
            identity_verified_at=(
                now if result.status == KycStageStatus.APPROVED else None
            ),
        )
        db.add(verification)
        db.flush()
    else:
        verification = existing
        verification.provider = result.provider
        verification.country = user.country
        verification.id_type = payload.id_type.value
        verification.id_number_masked = masked
        verification.id_number_hash = digest
        verification.identity_status = result.status.value
        verification.liveness_status = KycStageStatus.NOT_STARTED.value
        verification.liveness_score = None
        verification.liveness_verified_at = None
        verification.verified_first_name = result.first_name
        verification.verified_last_name = result.last_name
        verification.provider_reference = (
            result.provider_reference or verification.provider_reference
        )
        verification.attempt_count += 1
        verification.identity_verified_at = (
            now if result.status == KycStageStatus.APPROVED else None
        )

    new_overall = derive_overall_kyc_status(
        identity_status=verification.identity_status,
        liveness_status=verification.liveness_status,
    )
    status_changed = apply_kyc_result(
        db,
        user=user,
        new_status=new_overall,
        actor_type=user.role,
        actor_id=user.id,
        verification=verification,
        reason=result.rejection_reason,
        provider=result.provider,
        provider_reference=result.provider_reference,
        ip_address=ip_address,
    )
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="kyc.identity_submitted",
        entity_type="kyc_verification",
        entity_id=verification.id,
        ip_address=ip_address,
        details={
            "id_type": payload.id_type.value,
            "id_number_masked": masked,
            "result": result.status.value,
            "duplicate_id_hash": duplicate_id_hash,
        },
    )
    db.commit()
    db.refresh(user)
    db.refresh(verification)

    if status_changed and new_overall == KycStatus.REJECTED:
        msg = build_kyc_result_email(
            user,
            status=KycStatus.REJECTED,
            reason=result.rejection_reason,
            event_key=f"{verification.id}-id-{verification.attempt_count}",
        )
        background_tasks.add_task(_send_email_task, email_provider, msg)

    return build_kyc_status_response(user, verification)


def submit_liveness(
    db: Session,
    *,
    user: User,
    payload: SubmitLivenessRequest,
    provider_resolver: Callable[[str], VerificationProvider],
    background_tasks: BackgroundTasks,
    email_provider: EmailProvider,
    ip_address: str | None,
) -> KycStatusResponse:
    if not user.country or not user.phone_number:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Complete your profile before submitting liveness verification.",
        )
    if user.is_kyc_verified:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="KYC verification is already approved.",
        )

    verification = db.scalar(
        select(KycVerification)
        .where(KycVerification.user_id == user.id)
        .with_for_update()
    )
    if (
        verification is None
        or verification.identity_status != KycStageStatus.APPROVED.value
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Complete identity verification (BVN or NIN) before starting liveness check.",
        )

    _enforce_attempt_cap(user, verification)
    _enforce_user_throttle(user)

    provider = _resolve_provider_or_raise(provider_resolver, user.country)
    try:
        result = provider.verify_liveness(selfie_base64=payload.selfie_base64)
    except VerificationProviderError as exc:
        logger.warning("KYC liveness provider error: %s", exc)
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE
                if exc.retryable
                else status.HTTP_502_BAD_GATEWAY
            ),
            detail="Liveness verification provider is temporarily unavailable. Please try again.",
        ) from None

    now = datetime.now(UTC)
    verification.liveness_status = result.status.value
    verification.liveness_score = result.liveness_score
    verification.liveness_verified_at = (
        now if result.status == KycStageStatus.APPROVED else None
    )
    if result.provider_reference:
        verification.provider_reference = result.provider_reference
    verification.attempt_count += 1

    new_overall = derive_overall_kyc_status(
        identity_status=verification.identity_status,
        liveness_status=verification.liveness_status,
    )
    status_changed = apply_kyc_result(
        db,
        user=user,
        new_status=new_overall,
        actor_type=user.role,
        actor_id=user.id,
        verification=verification,
        reason=result.rejection_reason,
        provider=result.provider,
        provider_reference=result.provider_reference,
        ip_address=ip_address,
    )
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="kyc.liveness_submitted",
        entity_type="kyc_verification",
        entity_id=verification.id,
        ip_address=ip_address,
        details={
            "result": result.status.value,
            "liveness_score": result.liveness_score,
        },
    )
    db.commit()
    db.refresh(user)
    db.refresh(verification)

    if status_changed and new_overall in {KycStatus.APPROVED, KycStatus.REJECTED}:
        msg = build_kyc_result_email(
            user,
            status=new_overall,
            reason=result.rejection_reason,
            event_key=f"{verification.id}-live-{verification.attempt_count}",
        )
        background_tasks.add_task(_send_email_task, email_provider, msg)

    return build_kyc_status_response(user, verification)
