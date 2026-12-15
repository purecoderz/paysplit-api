from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
    status,
)

from app.api.deps import (
    DbSession,
    EmailProviderDep,
    KycProviderResolverDep,
    VerifiedEmailUser,
    user_rate_limit,
)
from app.schemas.kyc import (
    KycRequirementsResponse,
    MAX_SELFIE_BYTES,
    KycStatusResponse,
    SubmitIdentityRequest,
    SubmitLivenessRequest,
    detect_image_type,
)
from app.services import kyc as kyc_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/kyc", tags=["KYC"])


def _read_selfie(upload: UploadFile) -> SubmitLivenessRequest:
    data = upload.file.read(MAX_SELFIE_BYTES + 1)
    if len(data) > MAX_SELFIE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Selfie image must be 5 MB or smaller.",
        )
    if detect_image_type(data) is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Selfie must be a JPEG or PNG image.",
        )
    return SubmitLivenessRequest.from_image_bytes(data)


@router.get(
    "/requirements",
    response_model=KycRequirementsResponse,
    summary="Get KYC requirements for user's country",
    description="Returns supported identity types (`bvn`, `nin`) and liveness requirements for the user's configured country.",
    response_description="Regional KYC requirements",
    responses={
        400: {"description": "Profile incomplete (country/phone missing) or unsupported country"},
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def get_requirements(current_user: VerifiedEmailUser) -> KycRequirementsResponse:
    return kyc_service.get_kyc_requirements(current_user)


@router.get(
    "/status",
    response_model=KycStatusResponse,
    summary="Get current KYC status and next step",
    description="Returns per-stage identity and liveness status, masked ID, liveness score, KYC tier, and actionable `next_step`.",
    response_description="Current KYC verification status",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def get_status(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> KycStatusResponse:
    return kyc_service.get_kyc_status(db, current_user)


@router.post(
    "/identity",
    response_model=KycStatusResponse,
    summary="Submit BVN or NIN for identity verification",
    description="Verifies an 11-digit Nigerian BVN or NIN via the regional KYC provider. Raw identifiers are never stored—only a masked value and HMAC digest.",
    response_description="Identity verification processed",
    responses={
        400: {"description": "Profile incomplete or unsupported country"},
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        409: {"description": "Identity stage or full KYC is already approved"},
        429: {"description": "Per-user rate limit (5/min) or maximum KYC attempts (6) reached"},
        502: {"description": "Upstream verification provider returned a non-retryable error"},
        503: {"description": "Verification provider temporarily unavailable (retryable)"},
    },
    dependencies=[Depends(user_rate_limit("kyc.identity", max_requests=5, window_seconds=60))],
)
def submit_identity(
    payload: SubmitIdentityRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: VerifiedEmailUser,
    db: DbSession,
    provider_resolver: KycProviderResolverDep,
    email_provider: EmailProviderDep,
) -> KycStatusResponse:
    return kyc_service.submit_identity(
        db,
        user=current_user,
        payload=payload,
        provider_resolver=provider_resolver,
        background_tasks=background_tasks,
        email_provider=email_provider,
        ip_address=get_client_ip(request),
    )


@router.post(
    "/liveness",
    response_model=KycStatusResponse,
    summary="Upload selfie for ML liveness verification",
    description="Accepts a `multipart/form-data` JPEG or PNG selfie (`<= 5 MB`, checked by file signature). Passing both identity and liveness sets `kyc_status = approved` (`kyc_tier = 1`).",
    response_description="Liveness check processed",
    responses={
        400: {"description": "Profile incomplete or identity verification not yet approved"},
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        409: {"description": "KYC verification is already approved"},
        413: {"description": "Selfie image exceeds 5 MB limit"},
        415: {"description": "Unsupported media type (must be JPEG or PNG)"},
        429: {"description": "Per-user rate limit (5/min) or maximum KYC attempts (6) reached"},
        502: {"description": "Upstream verification provider returned a non-retryable error"},
        503: {"description": "Verification provider temporarily unavailable (retryable)"},
    },
    dependencies=[Depends(user_rate_limit("kyc.liveness", max_requests=5, window_seconds=60))],
)
def submit_liveness(
    selfie: Annotated[UploadFile, File(description="Selfie image (JPEG or PNG, max 5 MB).")],
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: VerifiedEmailUser,
    db: DbSession,
    provider_resolver: KycProviderResolverDep,
    email_provider: EmailProviderDep,
) -> KycStatusResponse:
    payload = _read_selfie(selfie)
    return kyc_service.submit_liveness(
        db,
        user=current_user,
        payload=payload,
        provider_resolver=provider_resolver,
        background_tasks=background_tasks,
        email_provider=email_provider,
        ip_address=get_client_ip(request),
    )
