from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol


class PaymentProviderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        status_code: int | None = None,
        provider_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.provider_code = provider_code


class WebhookSignatureError(PaymentProviderError):
    def __init__(self, message: str = "Invalid webhook signature.") -> None:
        super().__init__(message, retryable=False, status_code=401)


class WebhookPayloadError(PaymentProviderError):
    def __init__(self, message: str = "Malformed webhook payload.") -> None:
        super().__init__(message, retryable=False, status_code=400)


class WebhookEventKind(StrEnum):
    PAY_IN_CONFIRMED = "pay_in_confirmed"
    IGNORED = "ignored"


@dataclass(frozen=True, slots=True)
class VirtualAccountResult:
    provider: str
    provider_customer_id: str
    provider_account_id: str
    account_number: str
    account_name: str
    bank_name: str
    bank_code: str
    currency: str
    status: str = "active"


@dataclass(frozen=True, slots=True)
class BankInfo:
    name: str
    code: str
    country: str
    currency: str


@dataclass(frozen=True, slots=True)
class ResolvedAccountInfo:
    bank_code: str
    account_number: str
    account_name: str


@dataclass(frozen=True, slots=True)
class NormalizedWebhookEvent:
    provider: str
    provider_event_id: str
    event_type: str
    kind: WebhookEventKind
    raw_payload: dict[str, Any]
    provider_reference: str | None = None
    account_number: str | None = None
    amount_minor: int | None = None
    fee_minor: int = 0
    currency: str | None = None
    paid_at: datetime | None = None
    is_admin_test: bool = False


class PaymentProvider(Protocol):
    provider_name: str

    def create_virtual_account(
        self,
        *,
        email: str,
        first_name: str,
        last_name: str,
        phone_number: str | None = None,
        preferred_bank: str | None = None,
    ) -> VirtualAccountResult: ...

    def list_banks(self, *, country: str = "nigeria") -> list[BankInfo]: ...

    def resolve_bank_account(
        self, *, bank_code: str, account_number: str
    ) -> ResolvedAccountInfo: ...

    def verify_and_parse_webhook(
        self, *, headers: Mapping[str, str], raw_body: bytes
    ) -> NormalizedWebhookEvent: ...
