import hashlib
import hmac
import json

import httpx2
import pytest

from app.adapters.payments_paystack import PaystackPaymentProvider
from app.ports.payments import (
    PaymentProviderError,
    WebhookEventKind,
    WebhookPayloadError,
    WebhookSignatureError,
)


def _sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()


def test_paystack_create_virtual_account_success() -> None:
    calls: list[tuple[str, str, dict]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        calls.append((request.method, request.url.path, body))
        assert request.headers["authorization"] == "Bearer sk_test_secret"
        if request.url.path == "/customer":
            return httpx2.Response(
                200,
                json={
                    "status": True,
                    "message": "Customer created",
                    "data": {"id": 123, "customer_code": "CUS_abc123"},
                },
            )
        if request.url.path == "/dedicated_account":
            return httpx2.Response(
                200,
                json={
                    "status": True,
                    "message": "NUBAN successfully created",
                    "data": {
                        "id": 9991,
                        "account_number": "9012345678",
                        "account_name": "PAYSPLIT/ADA LOVELACE",
                        "currency": "NGN",
                        "active": True,
                        "bank": {"name": "Wema Bank", "id": 20, "slug": "wema-bank"},
                    },
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    provider = PaystackPaymentProvider(
        base_url="https://api.paystack.co",
        secret_key="sk_test_secret",
        preferred_bank="test-bank",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )

    result = provider.create_virtual_account(
        email="ada@example.com",
        first_name="Ada",
        last_name="Lovelace",
        phone_number="+2348012345678",
    )

    assert result.provider == "paystack"
    assert result.provider_customer_id == "CUS_abc123"
    assert result.provider_account_id == "9991"
    assert result.account_number == "9012345678"
    assert result.account_name == "PAYSPLIT/ADA LOVELACE"
    assert result.bank_name == "Wema Bank"
    assert result.bank_code == "wema-bank"
    assert result.currency == "NGN"
    assert result.status == "active"
    assert [c[1] for c in calls] == ["/customer", "/dedicated_account"]
    assert calls[1][2] == {"customer": "CUS_abc123", "preferred_bank": "test-bank"}


def test_paystack_list_banks_filters_inactive() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/bank"
        return httpx2.Response(
            200,
            json={
                "status": True,
                "data": [
                    {
                        "name": "Guaranty Trust Bank",
                        "code": "058",
                        "country": "Nigeria",
                        "currency": "NGN",
                        "active": True,
                    },
                    {
                        "name": "Inactive Bank",
                        "code": "999",
                        "country": "Nigeria",
                        "currency": "NGN",
                        "active": False,
                    },
                ],
            },
        )

    provider = PaystackPaymentProvider(
        secret_key="sk_test_secret",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    banks = provider.list_banks(country="nigeria")
    assert len(banks) == 1
    assert banks[0].code == "058"
    assert banks[0].name == "Guaranty Trust Bank"


def test_paystack_resolve_bank_account_success_and_422() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if "0000000000" in str(request.url):
            return httpx2.Response(
                422,
                json={"status": False, "message": "Could not resolve account name."},
            )
        return httpx2.Response(
            200,
            json={
                "status": True,
                "data": {
                    "account_number": "0123456789",
                    "account_name": "ADA LOVELACE",
                },
            },
        )

    provider = PaystackPaymentProvider(
        secret_key="sk_test_secret",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )

    resolved = provider.resolve_bank_account(
        bank_code="058", account_number="0123456789"
    )
    assert resolved.account_name == "ADA LOVELACE"
    assert resolved.account_number == "0123456789"

    with pytest.raises(PaymentProviderError) as exc_info:
        provider.resolve_bank_account(bank_code="058", account_number="0000000000")
    assert exc_info.value.status_code == 422
    assert exc_info.value.retryable is False


def test_paystack_webhook_signature_and_dva_parsing() -> None:
    secret = "sk_test_webhook_secret_key"
    provider = PaystackPaymentProvider(secret_key=secret, webhook_secret=secret)

    payload = {
        "event": "charge.success",
        "data": {
            "id": 44556677,
            "status": "success",
            "reference": "PSK_REF_001",
            "amount": 50000000,
            "fees": 10000,
            "currency": "NGN",
            "channel": "dedicated_nuban",
            "paid_at": "2026-12-09T09:30:00.000Z",
            "authorization": {
                "channel": "dedicated_nuban",
                "receiver_bank_account_number": "9000000001",
            },
            "metadata": {"is_admin_test": True},
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign(secret, raw_body)

    event = provider.verify_and_parse_webhook(
        headers={"X-Paystack-Signature": sig}, raw_body=raw_body
    )
    assert event.kind == WebhookEventKind.PAY_IN_CONFIRMED
    assert event.provider_event_id == "charge.success:44556677"
    assert event.provider_reference == "PSK_REF_001"
    assert event.account_number == "9000000001"
    assert event.amount_minor == 50000000
    assert event.fee_minor == 10000
    assert event.currency == "NGN"
    assert event.is_admin_test is True
    assert event.paid_at is not None


def test_paystack_webhook_event_id_falls_back_to_reference() -> None:
    secret = "sk_test_webhook_secret_key"
    provider = PaystackPaymentProvider(secret_key=secret, webhook_secret=secret)

    payload = {
        "event": "charge.success",
        "data": {
            "status": "success",
            "reference": "PSK_REF_NO_ID",
            "amount": 100000,
            "currency": "NGN",
            "channel": "dedicated_nuban",
            "authorization": {
                "receiver_bank_account_number": "9000000001",
            },
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    event = provider.verify_and_parse_webhook(
        headers={"x-paystack-signature": _sign(secret, raw_body)},
        raw_body=raw_body,
    )
    assert event.provider_event_id == "charge.success:PSK_REF_NO_ID"


def test_paystack_webhook_rejects_missing_or_tampered_signature() -> None:
    secret = "sk_test_webhook_secret_key"
    provider = PaystackPaymentProvider(secret_key=secret, webhook_secret=secret)
    raw_body = b'{"event":"charge.success","data":{}}'

    with pytest.raises(WebhookSignatureError):
        provider.verify_and_parse_webhook(headers={}, raw_body=raw_body)

    with pytest.raises(WebhookSignatureError):
        provider.verify_and_parse_webhook(
            headers={"x-paystack-signature": "bad_sig"}, raw_body=raw_body
        )

    sig = _sign(secret, raw_body)
    with pytest.raises(WebhookSignatureError):
        provider.verify_and_parse_webhook(
            headers={"x-paystack-signature": sig},
            raw_body=raw_body + b" ",
        )


def test_paystack_webhook_ignores_non_dva_and_rejects_bad_amount() -> None:
    secret = "sk_test_webhook_secret_key"
    provider = PaystackPaymentProvider(secret_key=secret, webhook_secret=secret)

    card_payload = json.dumps(
        {
            "event": "charge.success",
            "data": {"id": 99, "status": "success", "channel": "card"},
        }
    ).encode("utf-8")
    event = provider.verify_and_parse_webhook(
        headers={"x-paystack-signature": _sign(secret, card_payload)},
        raw_body=card_payload,
    )
    assert event.kind == WebhookEventKind.IGNORED
    assert event.provider_event_id == "charge.success:99"

    bad_amount_payload = json.dumps(
        {
            "event": "charge.success",
            "data": {
                "id": 100,
                "status": "success",
                "channel": "dedicated_nuban",
                "amount": 0,
                "currency": "NGN",
                "reference": "REF_ZERO",
                "authorization": {"receiver_bank_account_number": "9000000001"},
            },
        }
    ).encode("utf-8")
    with pytest.raises(WebhookPayloadError):
        provider.verify_and_parse_webhook(
            headers={"x-paystack-signature": _sign(secret, bad_amount_payload)},
            raw_body=bad_amount_payload,
        )


def test_paystack_sandbox_dva_fallback_only_on_test_key_when_enabled() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/customer":
            return httpx2.Response(
                200,
                json={
                    "status": True,
                    "data": {"id": 42, "customer_code": "CUS_starter_001"},
                },
            )
        if request.url.path == "/dedicated_account":
            return httpx2.Response(
                400,
                json={
                    "status": False,
                    "message": "Dedicated NUBAN is not available for your business",
                    "code": "feature_unavailable",
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    # 1. Enabled + sk_test_ -> deterministic 10-digit sandbox NUBAN.
    test_provider = PaystackPaymentProvider(
        secret_key="sk_test_starter_key",
        allow_sandbox_dva_fallback=True,
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    r1 = test_provider.create_virtual_account(
        email="ada@example.com", first_name="Ada", last_name="Lovelace"
    )
    r2 = test_provider.create_virtual_account(
        email="ada@example.com", first_name="Ada", last_name="Lovelace"
    )
    assert r1.account_number == r2.account_number
    assert len(r1.account_number) == 10 and r1.account_number.isdigit()
    assert r1.provider_customer_id == "CUS_starter_001"
    assert r1.provider_account_id == "sandbox_dva_CUS_starter_001"
    assert r1.bank_name == "Paystack Test Bank"
    assert r1.bank_code == "test-bank"
    assert r1.currency == "NGN"
    assert r1.status == "active"

    # 2. Disabled + sk_test_ -> raises PaymentProviderError.
    disabled_provider = PaystackPaymentProvider(
        secret_key="sk_test_starter_key",
        allow_sandbox_dva_fallback=False,
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(PaymentProviderError) as exc_disabled:
        disabled_provider.create_virtual_account(
            email="ada@example.com", first_name="Ada", last_name="Lovelace"
        )
    assert exc_disabled.value.provider_code == "feature_unavailable"

    # 3. Live key (sk_live_) -> NEVER falls back even if flag is True.
    live_provider = PaystackPaymentProvider(
        secret_key="sk_live_prod_key",
        allow_sandbox_dva_fallback=True,
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(PaymentProviderError) as exc_live:
        live_provider.create_virtual_account(
            email="ada@example.com", first_name="Ada", last_name="Lovelace"
        )
    assert exc_live.value.provider_code == "feature_unavailable"
