import uuid

from app.models.kyc_verification import KycIdType, KycStageStatus
from app.ports.email import EmailMessage
from app.ports.verification import (
    IdentityVerificationResult,
    LivenessVerificationResult,
)


class InMemoryEmailProvider:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self._seen_keys: dict[str, str] = {}

    def send(self, message: EmailMessage) -> str:
        if message.idempotency_key and message.idempotency_key in self._seen_keys:
            return self._seen_keys[message.idempotency_key]

        msg_id = f"mem_{uuid.uuid4().hex[:12]}"
        self.sent.append(message)
        if message.idempotency_key:
            self._seen_keys[message.idempotency_key] = msg_id
        return msg_id


class FakeVerificationProvider:
    provider_name = "dojah"
    VALID_BVNS = {"22222222222"}
    VALID_NINS = {"70123456789"}

    def __init__(self) -> None:
        self.fail_next_liveness: bool = False

    def verify_identity(
        self,
        *,
        id_type: KycIdType,
        id_number: str,
        first_name: str,
        last_name: str,
    ) -> IdentityVerificationResult:
        valid_pool = self.VALID_BVNS if id_type == KycIdType.BVN else self.VALID_NINS
        if id_number in valid_pool:
            return IdentityVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.APPROVED,
                first_name=first_name.upper(),
                last_name=last_name.upper(),
                provider_reference=f"fake_id_{uuid.uuid4().hex[:12]}",
            )
        return IdentityVerificationResult(
            provider=self.provider_name,
            status=KycStageStatus.REJECTED,
            rejection_reason=f"No valid {id_type.value.upper()} record found.",
        )

    def verify_liveness(
        self,
        *,
        selfie_base64: str,
    ) -> LivenessVerificationResult:
        if self.fail_next_liveness:
            self.fail_next_liveness = False
            return LivenessVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.REJECTED,
                liveness_score=18,
                rejection_reason="Liveness check did not pass.",
            )
        return LivenessVerificationResult(
            provider=self.provider_name,
            status=KycStageStatus.APPROVED,
            liveness_score=98,
            provider_reference=f"fake_live_{uuid.uuid4().hex[:12]}",
        )
