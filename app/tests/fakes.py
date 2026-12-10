from collections.abc import Mapping
from datetime import datetime
import hashlib
import hmac
import uuid

from app.adapters.payments_paystack import PaystackPaymentProvider
from app.models.kyc_verification import KycIdType, KycStageStatus
from app.ports.email import EmailMessage
from app.ports.payments import (
    BankInfo,
    NormalizedTransferResult,
    NormalizedWebhookEvent,
    PaymentProviderError,
    ResolvedAccountInfo,
    SignedWebhookPayload,
    TransferRecipientResult,
    TransferStatus,
    VirtualAccountResult,
)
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


class FakePaymentProvider:
    provider_name = "paystack"
    WEBHOOK_SECRET = "sk_test_fake_paystack_webhook_secret_32bytes"

    def __init__(self) -> None:
        self.provision_calls: int = 0
        self._account_seq: int = 9000000000
        self.transfer_calls: list[str] = []
        self.status_calls: list[str] = []
        self.transfers: dict[str, NormalizedTransferResult] = {}
        self.next_initiate_error: PaymentProviderError | None = None
        self.default_initiate_status: TransferStatus = TransferStatus.PENDING
        self._parser = PaystackPaymentProvider(
            secret_key="sk_test_unused",
            webhook_secret=self.WEBHOOK_SECRET,
        )

    def sign_webhook(self, raw_body: bytes) -> str:
        return hmac.new(
            self.WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha512
        ).hexdigest()

    def create_virtual_account(
        self,
        *,
        email: str,
        first_name: str,
        last_name: str,
        phone_number: str | None = None,
        preferred_bank: str | None = None,
    ) -> VirtualAccountResult:
        self.provision_calls += 1
        self._account_seq += 1
        return VirtualAccountResult(
            provider=self.provider_name,
            provider_customer_id=f"CUS_{uuid.uuid4().hex[:10]}",
            provider_account_id=f"DVA_{self._account_seq}",
            account_number=str(self._account_seq),
            account_name=f"PAYSPLIT/{first_name.upper()} {last_name.upper()}",
            bank_name="Wema Bank",
            bank_code="035",
            currency="NGN",
            status="active",
        )

    def list_banks(self, *, country: str = "nigeria") -> list[BankInfo]:
        return [
            BankInfo(name="Guaranty Trust Bank", code="058", country="Nigeria", currency="NGN"),
            BankInfo(name="Access Bank", code="044", country="Nigeria", currency="NGN"),
            BankInfo(name="Wema Bank", code="035", country="Nigeria", currency="NGN"),
        ]

    def resolve_bank_account(
        self, *, bank_code: str, account_number: str
    ) -> ResolvedAccountInfo:
        if account_number == "0000000000":
            raise PaymentProviderError(
                "Could not resolve account name.", retryable=False, status_code=422
            )
        return ResolvedAccountInfo(
            bank_code=bank_code,
            account_number=account_number,
            account_name="ADA LOVELACE",
        )

    def create_transfer_recipient(
        self,
        *,
        name: str,
        bank_code: str,
        account_number: str,
        currency: str = "NGN",
    ) -> TransferRecipientResult:
        return TransferRecipientResult(
            provider=self.provider_name,
            recipient_code=f"RCP_{bank_code}_{account_number[-4:]}",
            account_name=name.upper(),
        )

    def initiate_transfer(
        self,
        *,
        recipient_code: str,
        amount_minor: int,
        currency: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> NormalizedTransferResult:
        self.transfer_calls.append(idempotency_key)
        if self.next_initiate_error is not None:
            err = self.next_initiate_error
            self.next_initiate_error = None
            raise err
        if idempotency_key in self.transfers:
            return self.transfers[idempotency_key]
        res = NormalizedTransferResult(
            provider=self.provider_name,
            idempotency_key=idempotency_key,
            status=self.default_initiate_status,
            provider_transfer_code=f"TRF_{idempotency_key[-8:]}",
            provider_reference=idempotency_key,
            amount_minor=amount_minor,
            currency=currency,
        )
        self.transfers[idempotency_key] = res
        return res

    def get_transfer_status(
        self, *, idempotency_key: str
    ) -> NormalizedTransferResult:
        self.status_calls.append(idempotency_key)
        if idempotency_key not in self.transfers:
            return NormalizedTransferResult(
                provider=self.provider_name,
                idempotency_key=idempotency_key,
                status=TransferStatus.NOT_FOUND,
            )
        return self.transfers[idempotency_key]

    def verify_and_parse_webhook(
        self, *, headers: Mapping[str, str], raw_body: bytes
    ) -> NormalizedWebhookEvent:
        return self._parser.verify_and_parse_webhook(
            headers=headers, raw_body=raw_body
        )

    def build_test_payin_webhook(
        self,
        *,
        account_number: str,
        amount_minor: int,
        currency: str,
        reference: str,
        customer_email: str,
        paid_at: datetime | None = None,
    ) -> SignedWebhookPayload:
        return self._parser.build_test_payin_webhook(
            account_number=account_number,
            amount_minor=amount_minor,
            currency=currency,
            reference=reference,
            customer_email=customer_email,
            paid_at=paid_at,
        )
