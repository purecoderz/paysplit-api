import base64
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.models.kyc_verification import KycIdType, KycStageStatus
from app.models.user import KycStatus

NigeriaIdNumberStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^\d{11}$"),
]


class SubmitIdentityRequest(BaseModel):
    id_type: KycIdType = Field(description="Nigeria identity type: 'bvn' or 'nin'.")
    id_number: NigeriaIdNumberStr = Field(description="11-digit BVN or NIN.")


MAX_SELFIE_BYTES = 5 * 1024 * 1024
_IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
)


def detect_image_type(data: bytes) -> str | None:
    for signature, mime in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return mime
    return None


class SubmitLivenessRequest(BaseModel):
    """Internal model: validated selfie bytes re-encoded for the provider port."""

    selfie_base64: str = Field(min_length=16, repr=False)

    @classmethod
    def from_image_bytes(cls, data: bytes) -> "SubmitLivenessRequest":
        return cls(selfie_base64=base64.b64encode(data).decode("ascii"))


class KycNextStep(StrEnum):
    COMPLETE_PROFILE = "complete_profile"
    SUBMIT_IDENTITY = "submit_identity"
    RETRY_IDENTITY = "retry_identity"
    SUBMIT_LIVENESS = "submit_liveness"
    RETRY_LIVENESS = "retry_liveness"
    PENDING_REVIEW = "pending_review"
    CONTACT_SUPPORT = "contact_support"
    NONE = "none"


class KycRequirementsResponse(BaseModel):
    country: str
    supported_id_types: list[KycIdType]
    liveness_required: bool = True


class KycStatusResponse(BaseModel):
    kyc_status: KycStatus
    kyc_tier: int
    is_kyc_verified: bool
    country: str | None
    provider: str | None
    id_type: KycIdType | None
    id_number_masked: str | None
    identity_status: KycStageStatus
    liveness_status: KycStageStatus
    liveness_score: int | None
    rejection_reason: str | None
    attempt_count: int
    next_step: KycNextStep
    identity_verified_at: datetime | None
    liveness_verified_at: datetime | None
