from dataclasses import dataclass
from typing import Protocol

from app.models.kyc_verification import KycIdType, KycStageStatus


class VerificationProviderError(Exception):
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class IdentityVerificationResult:
    provider: str
    status: KycStageStatus
    first_name: str | None = None
    last_name: str | None = None
    provider_reference: str | None = None
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LivenessVerificationResult:
    provider: str
    status: KycStageStatus
    liveness_score: int | None = None
    provider_reference: str | None = None
    rejection_reason: str | None = None


class VerificationProvider(Protocol):
    provider_name: str

    def verify_identity(
        self,
        *,
        id_type: KycIdType,
        id_number: str,
        first_name: str,
        last_name: str,
    ) -> IdentityVerificationResult: ...

    def verify_liveness(
        self,
        *,
        selfie_base64: str,
    ) -> LivenessVerificationResult: ...
