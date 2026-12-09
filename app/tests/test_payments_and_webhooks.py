from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
from uuid import UUID

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import create_access_token, hash_password
from app.models.audit_log import AuditLog
from app.models.ledger import LedgerJournalEntry, LedgerPosting
from app.models.salary_account import SalaryAccount
from app.models.salary_inflow import SalaryInflow
from app.models.user import KycStatus, User
from app.models.webhook_event import WebhookEvent, WebhookProcessedStatus
from app.services.webhook import process_payment_webhook
from app.tests.conftest import TestingSessionLocal
from app.tests.fakes import FakePaymentProvider


def _create_user(
    db: Session,
    *,
    email: str,
    kyc_status: KycStatus = KycStatus.APPROVED,
    timezone: str = "Africa/Lagos",
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ada",
        last_name="Lovelace",
        email_verified_at=datetime.now(UTC),
        country="NG",
        phone_number="+2348012345678",
        timezone=timezone,
        kyc_status=kyc_status.value,
        kyc_tier=1 if kyc_status == KycStatus.APPROVED else 0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user_id=user.id, role=user.role)
    return user, {"Authorization": f"Bearer {token}"}


def _build_payin_payload(
    *,
    account_number: str,
    amount_minor: int = 60000000,
    fee_minor: int = 0,
    currency: str = "NGN",
    event_id: int = 1001,
    reference: str = "PSK_PAYIN_001",
    is_admin_test: bool = False,
) -> bytes:
    return json.dumps(
        {
            "event": "charge.success",
            "data": {
                "id": event_id,
                "status": "success",
                "reference": reference,
                "amount": amount_minor,
                "fees": fee_minor,
                "currency": currency,
                "channel": "dedicated_nuban",
                "paid_at": "2026-12-09T09:00:00.000Z",
                "authorization": {
                    "channel": "dedicated_nuban",
                    "receiver_bank_account_number": account_number,
                },
                "metadata": {"is_admin_test": is_admin_test},
            },
        }
    ).encode("utf-8")


def test_provision_requires_kyc_approved_and_is_idempotent(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _unverified, unverified_headers = _create_user(
        db, email="unverified@example.com", kyc_status=KycStatus.NOT_STARTED
    )
    res = client.post("/api/v1/salary-account/provision", headers=unverified_headers)
    assert res.status_code == 403
    assert fake_payments.provision_calls == 0

    _approved, approved_headers = _create_user(
        db, email="approved@example.com", kyc_status=KycStatus.APPROVED
    )
    # GET before provisioning returns 404.
    get_before = client.get("/api/v1/salary-account", headers=approved_headers)
    assert get_before.status_code == 404

    first = client.post("/api/v1/salary-account/provision", headers=approved_headers)
    assert first.status_code == 200
    body = first.json()
    assert body["provider"] == "paystack"
    assert body["status"] == "active"
    assert body["currency"] == "NGN"
    assert body["available_balance_minor"] == 0
    assert body["pending_reserved_minor"] == 0
    assert fake_payments.provision_calls == 1

    # Re-calling provision is idempotent and does not call provider again.
    second = client.post("/api/v1/salary-account/provision", headers=approved_headers)
    assert second.status_code == 200
    assert second.json()["id"] == body["id"]
    assert second.json()["account_number"] == body["account_number"]
    assert fake_payments.provision_calls == 1

    # Audit log written.
    audit_count = db.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.action == "salary_account.provisioned"
        )
    )
    assert audit_count == 1


def test_payin_webhook_credits_ledger_and_updates_derived_balance(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, headers = _create_user(db, email="salary@example.com")
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    assert prov.status_code == 200
    account_number = prov.json()["account_number"]

    raw_body = _build_payin_payload(
        account_number=account_number,
        amount_minor=60000000,
        fee_minor=5000,
        event_id=2001,
        reference="PSK_SAL_DEC_001",
    )
    sig = fake_payments.sign_webhook(raw_body)

    res = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": sig,
        },
    )
    assert res.status_code == 200
    ack = res.json()
    assert ack["status"] == "processed"
    assert ack["event_id"] == "charge.success:2001"
    assert ack["inflow_id"] is not None

    # Derived balance on GET /salary-account reflects the 600,000 NGN credit.
    acct_res = client.get("/api/v1/salary-account", headers=headers)
    assert acct_res.status_code == 200
    assert acct_res.json()["available_balance_minor"] == 60000000
    assert acct_res.json()["pending_reserved_minor"] == 0

    inflow = db.get(SalaryInflow, UUID(ack["inflow_id"]))
    assert inflow is not None
    assert inflow.user_id == user.id
    assert inflow.amount_minor == 60000000
    assert inflow.allocated_amount_minor == 0
    assert inflow.fee_minor == 5000
    assert inflow.pay_cycle == "2026-12"

    # Exactly 1 balanced journal entry (2 postings).
    entry_count = db.scalar(select(func.count(LedgerJournalEntry.id)))
    posting_count = db.scalar(select(func.count(LedgerPosting.id)))
    assert entry_count == 1
    assert posting_count == 2


def test_webhook_rejects_invalid_signature_and_unknown_provider(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _user, headers = _create_user(db, email="sig@example.com")
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    account_number = prov.json()["account_number"]

    raw_body = _build_payin_payload(account_number=account_number, event_id=3001)
    bad = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": "invalid_signature",
        },
    )
    assert bad.status_code == 401

    unknown_provider = client.post(
        "/api/v1/webhooks/payments/unknown_vendor",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(raw_body),
        },
    )
    assert unknown_provider.status_code == 404

    assert db.scalar(select(func.count(SalaryInflow.id))) == 0
    assert db.scalar(select(func.count(WebhookEvent.id))) == 0
    assert db.scalar(select(func.count(LedgerJournalEntry.id))) == 0


def test_duplicate_and_concurrent_webhooks_credit_once(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _user, headers = _create_user(db, email="dedupe@example.com")
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    account_number = prov.json()["account_number"]

    # 1. Sequential duplicate (same event_id).
    raw_body = _build_payin_payload(
        account_number=account_number,
        amount_minor=25000000,
        event_id=4001,
        reference="PSK_DUP_001",
    )
    sig = fake_payments.sign_webhook(raw_body)
    r1 = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw_body,
        headers={"Content-Type": "application/json", "x-paystack-signature": sig},
    )
    r2 = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw_body,
        headers={"Content-Type": "application/json", "x-paystack-signature": sig},
    )
    assert r1.status_code == 200 and r1.json()["status"] == "processed"
    assert r2.status_code == 200 and r2.json()["status"] == "duplicate"

    # 2. Different event_id, SAME provider_reference -> still deduped!
    raw_body_same_ref = _build_payin_payload(
        account_number=account_number,
        amount_minor=25000000,
        event_id=4002,
        reference="PSK_DUP_001",
    )
    r3 = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw_body_same_ref,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(raw_body_same_ref),
        },
    )
    assert r3.status_code == 200 and r3.json()["status"] == "duplicate"

    # 3. Concurrent duplicate deliveries of a fresh event across real DB sessions.
    concurrent_body = _build_payin_payload(
        account_number=account_number,
        amount_minor=10000000,
        event_id=5001,
        reference="PSK_CONC_001",
    )
    concurrent_headers = {
        "x-paystack-signature": fake_payments.sign_webhook(concurrent_body)
    }

    def _deliver() -> str:
        session = TestingSessionLocal()
        try:
            ack = process_payment_webhook(
                session,
                provider_name="paystack",
                headers=concurrent_headers,
                raw_body=concurrent_body,
                payment_provider=fake_payments,
            )
            return ack.status
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(lambda _: _deliver(), range(4)))

    assert statuses.count("processed") == 1
    assert statuses.count("duplicate") == 3

    # Total credited = 25,000,000 + 10,000,000 = 35,000,000 kobo.
    acct_res = client.get("/api/v1/salary-account", headers=headers)
    assert acct_res.json()["available_balance_minor"] == 35000000
    assert db.scalar(select(func.count(SalaryInflow.id))) == 2
    assert db.scalar(select(func.count(LedgerJournalEntry.id))) == 2


def test_webhook_ignores_unknown_account_currency_mismatch_and_non_dva(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _user, headers = _create_user(db, email="ignore@example.com")
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    account_number = prov.json()["account_number"]

    # Unknown account number
    unknown_body = _build_payin_payload(
        account_number="9999999999", event_id=6001, reference="PSK_UNK_1"
    )
    r1 = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=unknown_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(unknown_body),
        },
    )
    assert r1.status_code == 200 and r1.json()["status"] == "ignored"

    # Currency mismatch (USD sent to NGN salary account)
    usd_body = _build_payin_payload(
        account_number=account_number,
        currency="USD",
        event_id=6002,
        reference="PSK_USD_1",
    )
    r2 = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=usd_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(usd_body),
        },
    )
    assert r2.status_code == 200 and r2.json()["status"] == "ignored"

    # Non-DVA event
    non_dva_body = json.dumps(
        {"event": "customeridentification.success", "data": {"id": 6003}}
    ).encode("utf-8")
    r3 = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=non_dva_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(non_dva_body),
        },
    )
    assert r3.status_code == 200 and r3.json()["status"] == "ignored"

    ignored_count = db.scalar(
        select(func.count(WebhookEvent.id)).where(
            WebhookEvent.processed_status == WebhookProcessedStatus.IGNORED.value
        )
    )
    assert ignored_count == 3
    assert db.scalar(select(func.count(SalaryInflow.id))) == 0


def test_banks_list_and_resolve_account_endpoints(
    client: TestClient,
    db: Session,
) -> None:
    _user, headers = _create_user(
        db, email="banks@example.com", kyc_status=KycStatus.NOT_STARTED
    )

    banks_res = client.get("/api/v1/banks", headers=headers)
    assert banks_res.status_code == 200
    codes = {b["code"] for b in banks_res.json()}
    assert {"058", "044", "035"}.issubset(codes)

    ok_res = client.post(
        "/api/v1/beneficiaries/resolve-account",
        json={"bank_code": "058", "account_number": "0123456789"},
        headers=headers,
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["account_name"] == "ADA LOVELACE"

    bad_res = client.post(
        "/api/v1/beneficiaries/resolve-account",
        json={"bank_code": "058", "account_number": "0000000000"},
        headers=headers,
    )
    assert bad_res.status_code == 422


def test_salary_inflow_allocated_amount_db_check_constraint(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _user, headers = _create_user(db, email="bounds@example.com")
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    account_number = prov.json()["account_number"]

    raw_body = _build_payin_payload(
        account_number=account_number,
        amount_minor=100000,
        event_id=7001,
        reference="PSK_BOUNDS_1",
    )
    res = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(raw_body),
        },
    )
    inflow_id = UUID(res.json()["inflow_id"])
    inflow = db.get(SalaryInflow, inflow_id)
    assert inflow is not None

    inflow.allocated_amount_minor = 100001
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
