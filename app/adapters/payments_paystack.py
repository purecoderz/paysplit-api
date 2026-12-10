from collections.abc import Mapping
from datetime import UTC, datetime
import hashlib
import hmac
import json
from typing import Any

import httpx2

from app.core.config import settings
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
    WebhookEventKind,
    WebhookPayloadError,
    WebhookSignatureError,
)


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _derive_paystack_event_id(
    event_type: str, data: dict[str, Any], raw_body: bytes
) -> str:
    data_id = data.get("id")
    if data_id is not None and not isinstance(data_id, bool):
        text_id = str(data_id).strip()
        if text_id:
            return f"{event_type}:{text_id}"

    reference = data.get("reference")
    if isinstance(reference, str) and reference.strip():
        return f"{event_type}:{reference.strip()}"

    digest = hashlib.sha256(raw_body).hexdigest()[:32]
    return f"{event_type}:{digest}"


def _extract_dva_account_number(data: dict[str, Any]) -> str | None:
    auth = data.get("authorization")
    if isinstance(auth, dict):
        for key in ("receiver_bank_account_number", "account_number"):
            val = auth.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    dedicated = data.get("dedicated_account")
    if isinstance(dedicated, dict):
        val = dedicated.get("account_number")
        if isinstance(val, str) and val.strip():
            return val.strip()

    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        val = metadata.get("receiver_account_number")
        if isinstance(val, str) and val.strip():
            return val.strip()

    return None


def _derive_sandbox_nuban(customer_code: str) -> str:
    digest = hashlib.sha256(customer_code.encode("utf-8")).hexdigest()
    suffix = int(digest[:12], 16) % 100_000_000
    return f"99{suffix:08d}"


def _normalize_paystack_transfer_status(raw_status: Any) -> TransferStatus:
    val = str(raw_status or "").strip().lower()
    if val == "success":
        return TransferStatus.SUCCESS
    if val == "reversed":
        return TransferStatus.REVERSED
    if val in {"failed", "abandoned", "rejected"}:
        return TransferStatus.FAILED
    return TransferStatus.PENDING


class PaystackPaymentProvider:
    provider_name = "paystack"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        secret_key: str | None = None,
        webhook_secret: str | None = None,
        preferred_bank: str | None = None,
        allow_sandbox_dva_fallback: bool | None = None,
        allow_sandbox_transfer_fallback: bool | None = None,
        timeout: float = 15.0,
        client: httpx2.Client | None = None,
    ) -> None:
        self._base_url = (
            settings.PAYSTACK_BASE_URL if base_url is None else base_url
        ).rstrip("/")
        self._secret_key = (
            settings.PAYSTACK_SECRET_KEY if secret_key is None else secret_key
        )
        effective_webhook_secret = (
            settings.PAYSTACK_WEBHOOK_SECRET
            if webhook_secret is None
            else webhook_secret
        )
        self._webhook_secret = effective_webhook_secret or self._secret_key
        self._preferred_bank = (
            settings.PAYSTACK_PREFERRED_BANK
            if preferred_bank is None
            else preferred_bank
        )
        self._allow_sandbox_dva_fallback = (
            settings.PAYSTACK_ALLOW_SANDBOX_DVA_FALLBACK
            if allow_sandbox_dva_fallback is None
            else allow_sandbox_dva_fallback
        )
        self._allow_sandbox_transfer_fallback = (
            settings.PAYSTACK_ALLOW_SANDBOX_TRANSFER_FALLBACK
            if allow_sandbox_transfer_fallback is None
            else allow_sandbox_transfer_fallback
        )
        self._timeout = timeout
        self._client = client

    def _auth_headers(self) -> dict[str, str]:
        if not self._secret_key:
            raise PaymentProviderError(
                "Paystack credentials (PAYSTACK_SECRET_KEY) are not configured.",
                retryable=False,
            )
        return {
            "Authorization": f"Bearer {self._secret_key}",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = self._auth_headers()
        url = f"{self._base_url}{path}"
        try:
            if self._client is not None:
                response = self._client.request(
                    method, url, headers=headers, params=params, json=json_body
                )
            else:
                with httpx2.Client(timeout=self._timeout) as client:
                    response = client.request(
                        method, url, headers=headers, params=params, json=json_body
                    )
        except httpx2.HTTPError as exc:
            raise PaymentProviderError(
                "Payment provider network or timeout error.", retryable=True
            ) from exc

        try:
            body = response.json()
        except ValueError as exc:
            raise PaymentProviderError(
                f"Payment provider returned non-JSON response (HTTP {response.status_code}).",
                retryable=response.status_code >= 500,
                status_code=response.status_code,
            ) from exc

        if not isinstance(body, dict):
            raise PaymentProviderError(
                "Payment provider returned unexpected response format.",
                retryable=False,
                status_code=response.status_code,
            )

        provider_code = (
            str(body.get("code")).strip()
            if isinstance(body.get("code"), str) and body.get("code").strip()
            else None
        )

        if response.status_code >= 500:
            raise PaymentProviderError(
                str(body.get("message") or "Payment provider server error."),
                retryable=True,
                status_code=response.status_code,
                provider_code=provider_code,
            )

        if response.status_code >= 400 or body.get("status") is not True:
            raise PaymentProviderError(
                str(body.get("message") or "Payment provider rejected the request."),
                retryable=response.status_code == 429,
                status_code=response.status_code,
                provider_code=provider_code,
            )

        return body

    def create_virtual_account(
        self,
        *,
        email: str,
        first_name: str,
        last_name: str,
        phone_number: str | None = None,
        preferred_bank: str | None = None,
    ) -> VirtualAccountResult:
        customer_payload: dict[str, Any] = {
            "email": email,
            "first_name": first_name,
            "last_name": last_name,
        }
        if phone_number:
            customer_payload["phone"] = phone_number

        customer_resp = self._request("POST", "/customer", json_body=customer_payload)
        customer_data = customer_resp.get("data")
        if not isinstance(customer_data, dict):
            raise PaymentProviderError(
                "Paystack customer response missing data.", retryable=False
            )
        customer_code = str(
            customer_data.get("customer_code") or customer_data.get("id") or ""
        ).strip()
        if not customer_code:
            raise PaymentProviderError(
                "Paystack customer response missing customer_code.", retryable=False
            )

        dva_payload: dict[str, Any] = {
            "customer": customer_code,
            "preferred_bank": (preferred_bank or self._preferred_bank).strip(),
        }
        try:
            dva_resp = self._request("POST", "/dedicated_account", json_body=dva_payload)
        except PaymentProviderError as exc:
            if (
                exc.provider_code == "feature_unavailable"
                and self._allow_sandbox_dva_fallback
                and self._secret_key.startswith("sk_test_")
            ):
                return VirtualAccountResult(
                    provider=self.provider_name,
                    provider_customer_id=customer_code,
                    provider_account_id=f"sandbox_dva_{customer_code}",
                    account_number=_derive_sandbox_nuban(customer_code),
                    account_name=f"PAYSPLIT/{first_name.strip().upper()} {last_name.strip().upper()}",
                    bank_name="Paystack Test Bank",
                    bank_code="test-bank",
                    currency="NGN",
                    status="active",
                )
            raise
        dva_data = dva_resp.get("data")
        if not isinstance(dva_data, dict):
            raise PaymentProviderError(
                "Paystack dedicated account response missing data.", retryable=False
            )

        account_number = str(dva_data.get("account_number") or "").strip()
        account_name = str(dva_data.get("account_name") or "").strip()
        provider_account_id = str(dva_data.get("id") or "").strip()
        bank = dva_data.get("bank") if isinstance(dva_data.get("bank"), dict) else {}
        bank_name = str(bank.get("name") or "").strip()
        bank_code = str(
            bank.get("code") or bank.get("slug") or bank.get("id") or ""
        ).strip()
        currency = str(dva_data.get("currency") or "NGN").strip().upper()
        is_active = bool(dva_data.get("active", True))

        if not account_number or not account_name or not bank_name or not provider_account_id:
            raise PaymentProviderError(
                "Paystack dedicated account response missing required account fields.",
                retryable=False,
            )

        return VirtualAccountResult(
            provider=self.provider_name,
            provider_customer_id=customer_code,
            provider_account_id=provider_account_id,
            account_number=account_number,
            account_name=account_name,
            bank_name=bank_name,
            bank_code=bank_code or bank_name.lower().replace(" ", "-"),
            currency=currency,
            status="active" if is_active else "pending",
        )

    def list_banks(self, *, country: str = "nigeria") -> list[BankInfo]:
        body = self._request("GET", "/bank", params={"country": country})
        items = body.get("data")
        if not isinstance(items, list):
            raise PaymentProviderError(
                "Paystack bank list response missing data.", retryable=False
            )

        banks: list[BankInfo] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("active") is False:
                continue
            name = str(item.get("name") or "").strip()
            code = str(item.get("code") or "").strip()
            if not name or not code:
                continue
            banks.append(
                BankInfo(
                    name=name,
                    code=code,
                    country=str(item.get("country") or country).strip(),
                    currency=str(item.get("currency") or "NGN").strip().upper(),
                )
            )
        return banks

    def resolve_bank_account(
        self, *, bank_code: str, account_number: str
    ) -> ResolvedAccountInfo:
        body = self._request(
            "GET",
            "/bank/resolve",
            params={
                "account_number": account_number.strip(),
                "bank_code": bank_code.strip(),
            },
        )
        data = body.get("data")
        if not isinstance(data, dict):
            raise PaymentProviderError(
                "Paystack resolve response missing data.", retryable=False
            )
        account_name = str(data.get("account_name") or "").strip()
        resolved_number = str(data.get("account_number") or account_number).strip()
        if not account_name:
            raise PaymentProviderError(
                "Unable to resolve account name.", retryable=False, status_code=422
            )
        return ResolvedAccountInfo(
            bank_code=bank_code.strip(),
            account_number=resolved_number,
            account_name=account_name,
        )

    def create_transfer_recipient(
        self,
        *,
        name: str,
        bank_code: str,
        account_number: str,
        currency: str = "NGN",
    ) -> TransferRecipientResult:
        body = self._request(
            "POST",
            "/transferrecipient",
            json_body={
                "type": "nuban",
                "name": name.strip(),
                "account_number": account_number.strip(),
                "bank_code": bank_code.strip(),
                "currency": currency.strip().upper(),
            },
        )
        data = body.get("data")
        if not isinstance(data, dict):
            raise PaymentProviderError(
                "Paystack transfer recipient response missing data.", retryable=False
            )
        recipient_code = str(data.get("recipient_code") or "").strip()
        if not recipient_code:
            raise PaymentProviderError(
                "Paystack transfer recipient response missing recipient_code.",
                retryable=False,
            )
        details = data.get("details") if isinstance(data.get("details"), dict) else {}
        account_name = str(details.get("account_name") or "").strip() or None
        return TransferRecipientResult(
            provider=self.provider_name,
            recipient_code=recipient_code,
            account_name=account_name,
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
        payload: dict[str, Any] = {
            "source": "balance",
            "amount": amount_minor,
            "recipient": recipient_code.strip(),
            "reference": idempotency_key.strip(),
            "currency": currency.strip().upper(),
        }
        if reason and reason.strip():
            payload["reason"] = reason.strip()[:100]

        try:
            body = self._request("POST", "/transfer", json_body=payload)
        except PaymentProviderError as exc:
            if (
                self._allow_sandbox_transfer_fallback
                and self._secret_key.startswith("sk_test_")
                and (
                    exc.provider_code == "feature_unavailable"
                    or "starter business" in str(exc).lower()
                )
            ):
                return NormalizedTransferResult(
                    provider=self.provider_name,
                    idempotency_key=idempotency_key,
                    status=TransferStatus.PENDING,
                    provider_transfer_code=f"TRF_sandbox_{idempotency_key[-10:]}",
                    provider_reference=idempotency_key,
                    amount_minor=amount_minor,
                    currency=currency.strip().upper(),
                )
            raise
        data = body.get("data")
        if not isinstance(data, dict):
            raise PaymentProviderError(
                "Paystack transfer response missing data.", retryable=True
            )
        status_norm = _normalize_paystack_transfer_status(data.get("status"))
        transfer_code = str(data.get("transfer_code") or "").strip() or None
        provider_ref = str(data.get("reference") or idempotency_key).strip()
        resp_currency = str(data.get("currency") or currency).strip().upper()
        resp_amount = data.get("amount")
        amount_val = (
            resp_amount
            if isinstance(resp_amount, int) and not isinstance(resp_amount, bool)
            else amount_minor
        )
        failure_reason = str(data.get("reason") or "").strip() or None
        return NormalizedTransferResult(
            provider=self.provider_name,
            idempotency_key=idempotency_key,
            status=status_norm,
            provider_transfer_code=transfer_code,
            provider_reference=provider_ref,
            amount_minor=amount_val,
            currency=resp_currency,
            failure_reason=failure_reason if status_norm in {TransferStatus.FAILED, TransferStatus.REVERSED} else None,
        )

    def get_transfer_status(
        self, *, idempotency_key: str
    ) -> NormalizedTransferResult:
        try:
            body = self._request("GET", f"/transfer/verify/{idempotency_key.strip()}")
        except PaymentProviderError as exc:
            if exc.status_code == 404:
                return NormalizedTransferResult(
                    provider=self.provider_name,
                    idempotency_key=idempotency_key,
                    status=TransferStatus.NOT_FOUND,
                )
            raise

        data = body.get("data")
        if not isinstance(data, dict):
            raise PaymentProviderError(
                "Paystack transfer verify response missing data.", retryable=True
            )
        status_norm = _normalize_paystack_transfer_status(data.get("status"))
        transfer_code = str(data.get("transfer_code") or "").strip() or None
        provider_ref = str(data.get("reference") or idempotency_key).strip()
        resp_currency = str(data.get("currency") or "").strip().upper() or None
        resp_amount = data.get("amount")
        amount_val = (
            resp_amount
            if isinstance(resp_amount, int) and not isinstance(resp_amount, bool)
            else None
        )
        failure_reason = str(data.get("reason") or "").strip() or None
        return NormalizedTransferResult(
            provider=self.provider_name,
            idempotency_key=idempotency_key,
            status=status_norm,
            provider_transfer_code=transfer_code,
            provider_reference=provider_ref,
            amount_minor=amount_val,
            currency=resp_currency,
            failure_reason=failure_reason if status_norm in {TransferStatus.FAILED, TransferStatus.REVERSED} else None,
        )

    def verify_and_parse_webhook(
        self, *, headers: Mapping[str, str], raw_body: bytes
    ) -> NormalizedWebhookEvent:
        if not self._webhook_secret:
            raise WebhookSignatureError("Webhook secret is not configured.")

        signature = None
        for key, value in headers.items():
            if key.lower() == "x-paystack-signature":
                signature = value.strip()
                break

        if not signature:
            raise WebhookSignatureError("Missing x-paystack-signature header.")

        expected = hmac.new(
            self._webhook_secret.encode("utf-8"), raw_body, hashlib.sha512
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise WebhookSignatureError("Invalid x-paystack-signature.")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookPayloadError("Webhook body is not valid JSON.") from exc

        if not isinstance(payload, dict):
            raise WebhookPayloadError("Webhook JSON payload must be an object.")

        event_type = str(payload.get("event") or "").strip()
        if not event_type:
            raise WebhookPayloadError("Webhook payload missing 'event' field.")

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}

        provider_event_id = _derive_paystack_event_id(event_type, data, raw_body)

        if event_type == "charge.success":
            status_val = str(data.get("status") or "").strip().lower()
            channel = str(data.get("channel") or "").strip().lower()
            auth = data.get("authorization")
            auth_channel = (
                str(auth.get("channel") or "").strip().lower()
                if isinstance(auth, dict)
                else ""
            )
            if status_val == "success" and (
                channel == "dedicated_nuban" or auth_channel == "dedicated_nuban"
            ):
                amount = data.get("amount")
                if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                    raise WebhookPayloadError(
                        "Pay-in webhook amount must be a positive integer in minor units."
                    )
                fees_raw = data.get("fees")
                if fees_raw is None:
                    fee_minor = 0
                elif isinstance(fees_raw, bool) or not isinstance(fees_raw, int) or fees_raw < 0:
                    raise WebhookPayloadError(
                        "Pay-in webhook fees must be a non-negative integer in minor units."
                    )
                else:
                    fee_minor = fees_raw

                reference = str(data.get("reference") or "").strip()
                currency = str(data.get("currency") or "").strip().upper()
                account_number = _extract_dva_account_number(data)
                if not reference or not currency or not account_number:
                    raise WebhookPayloadError(
                        "Pay-in webhook missing reference, currency, or receiver account number."
                    )

                metadata = data.get("metadata")
                is_admin_test = bool(
                    isinstance(metadata, dict) and metadata.get("is_admin_test") is True
                )
                paid_at = _parse_iso_datetime(
                    data.get("paid_at") or data.get("paidAt")
                )

                return NormalizedWebhookEvent(
                    provider=self.provider_name,
                    provider_event_id=provider_event_id,
                    event_type=event_type,
                    kind=WebhookEventKind.PAY_IN_CONFIRMED,
                    raw_payload=payload,
                    provider_reference=reference,
                    account_number=account_number,
                    amount_minor=amount,
                    fee_minor=fee_minor,
                    currency=currency,
                    paid_at=paid_at,
                    is_admin_test=is_admin_test,
                )

        if event_type in {"transfer.success", "transfer.failed", "transfer.reversed"}:
            reference = str(data.get("reference") or "").strip()
            if not reference:
                raise WebhookPayloadError(
                    "Transfer webhook missing reference."
                )
            transfer_code = str(data.get("transfer_code") or "").strip() or None
            currency = str(data.get("currency") or "").strip().upper() or None
            raw_amount = data.get("amount")
            amount_minor = (
                raw_amount
                if isinstance(raw_amount, int) and not isinstance(raw_amount, bool) and raw_amount > 0
                else None
            )
            failure_reason = (
                str(data.get("reason") or data.get("failures") or "").strip() or None
            )
            kind_map = {
                "transfer.success": WebhookEventKind.TRANSFER_SUCCESS,
                "transfer.failed": WebhookEventKind.TRANSFER_FAILED,
                "transfer.reversed": WebhookEventKind.TRANSFER_REVERSED,
            }
            return NormalizedWebhookEvent(
                provider=self.provider_name,
                provider_event_id=provider_event_id,
                event_type=event_type,
                kind=kind_map[event_type],
                raw_payload=payload,
                provider_reference=reference,
                amount_minor=amount_minor,
                currency=currency,
                transfer_code=transfer_code,
                failure_reason=failure_reason,
            )

        return NormalizedWebhookEvent(
            provider=self.provider_name,
            provider_event_id=provider_event_id,
            event_type=event_type,
            kind=WebhookEventKind.IGNORED,
            raw_payload=payload,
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
        if not self._secret_key.startswith("sk_test_"):
            raise PaymentProviderError(
                "Test pay-in simulation is only permitted with Paystack test keys (sk_test_).",
                retryable=False,
                status_code=403,
            )
        if not self._webhook_secret:
            raise PaymentProviderError(
                "Paystack webhook secret is not configured.",
                retryable=False,
                status_code=500,
            )
        timestamp = (paid_at or datetime.now(UTC)).isoformat()
        payload = {
            "event": "charge.success",
            "data": {
                "status": "success",
                "reference": reference,
                "amount": amount_minor,
                "fees": 0,
                "currency": currency.strip().upper(),
                "channel": "dedicated_nuban",
                "paid_at": timestamp,
                "customer": {"email": customer_email},
                "authorization": {
                    "channel": "dedicated_nuban",
                    "receiver_bank_account_number": account_number,
                },
            },
        }
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        signature = hmac.new(
            self._webhook_secret.encode("utf-8"), raw_body, hashlib.sha512
        ).hexdigest()
        return SignedWebhookPayload(
            headers={"x-paystack-signature": signature},
            raw_body=raw_body,
        )
