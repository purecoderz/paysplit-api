from datetime import UTC, date, datetime
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import create_access_token, hash_password
from app.models.email_delivery import EmailDelivery, EmailDeliveryStatus
from app.models.outbound_transfer import OutboundTransfer
from app.models.salary_inflow import SalaryInflow
from app.models.user import KycStatus, User, UserRole
from app.ports.email import EmailDeliveryError, EmailMessage
from app.services.notifications import (
    notify_disbursement_receipt,
    notify_salary_received,
    notify_transfer_failed,
    send_monthly_split_summaries,
)
from app.services.pdf import PdfLine, build_simple_pdf, format_minor_currency
from app.tests.fakes import FakePaymentProvider


class _RecordingEmailProvider:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[EmailMessage] = []
        self.fail = fail

    def send(self, message: EmailMessage) -> str | None:
        if self.fail:
            raise EmailDeliveryError("Simulated Resend outage", retryable=True)
        self.sent.append(message)
        return f"msg-{len(self.sent)}"


def _create_user(
    db: Session,
    *,
    email: str,
    kyc_approved: bool = True,
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ada",
        last_name="Lovelace",
        role=UserRole.CUSTOMER.value,
        email_verified_at=datetime.now(UTC),
        country="NG",
        phone_number="+2348012345678",
        expected_salary_day=25,
        kyc_status=KycStatus.APPROVED.value if kyc_approved else KycStatus.NOT_STARTED.value,
        kyc_tier=1 if kyc_approved else 0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user_id=user.id, role=user.role)
    return user, {"Authorization": f"Bearer {token}"}


def _setup_salary_and_split(
    client: TestClient,
    db: Session,
    user: User,
    headers: dict[str, str],
) -> tuple[SalaryInflow, OutboundTransfer]:
    # Provision salary account
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    assert prov.status_code == 200, prov.text
    account_number = prov.json()["account_number"]

    # Create wallet + active 40% rule
    w_resp = client.post(
        "/api/v1/wallets",
        headers=headers,
        json={"name": "Savings", "category": "savings", "target_minor": 10000000},
    )
    assert w_resp.status_code == 201, w_resp.text
    wallet_id = w_resp.json()["id"]

    r1 = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Save 40%",
            "wallet_id": wallet_id,
            "method": "percentage",
            "percentage_bps": 4000,
            "priority": 1,
        },
    )
    assert r1.status_code == 201, r1.text
    assert (
        client.post(f"/api/v1/split-rules/{r1.json()['id']}/activate", headers=headers).status_code
        == 200
    )

    # Create beneficiary + active 30% rule
    b_resp = client.post(
        "/api/v1/beneficiaries",
        headers=headers,
        json={
            "name": "Landlord",
            "category": "rent",
            "bank_name": "GTBank",
            "bank_code": "058",
            "account_number": "0123456789",
            "account_name": "Landlord Account",
        },
    )
    assert b_resp.status_code == 201, b_resp.text
    ben_id = b_resp.json()["id"]

    r2 = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Rent 30%",
            "beneficiary_id": ben_id,
            "method": "percentage",
            "percentage_bps": 3000,
            "priority": 2,
        },
    )
    assert r2.status_code == 201, r2.text
    assert (
        client.post(f"/api/v1/split-rules/{r2.json()['id']}/activate", headers=headers).status_code
        == 200
    )

    # Trigger confirmed salary pay-in of NGN 100,000.00 (10_000_000 kobo)
    fake_provider = FakePaymentProvider()
    signed = fake_provider.build_test_payin_webhook(
        account_number=account_number,
        amount_minor=10_000_000,
        currency="NGN",
        reference=f"PAYIN-{uuid4().hex[:10]}",
        customer_email=user.email,
    )
    wh_resp = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=signed.raw_body,
        headers={**signed.headers, "Content-Type": "application/json"},
    )
    assert wh_resp.status_code == 200, wh_resp.text

    inflow = db.scalar(select(SalaryInflow).where(SalaryInflow.user_id == user.id))
    transfer = db.scalar(
        select(OutboundTransfer).where(OutboundTransfer.user_id == user.id)
    )
    assert inflow is not None
    assert transfer is not None
    return inflow, transfer


def test_dashboard_history_receipts_and_statements(
    client: TestClient, db: Session
) -> None:
    user_a, headers_a = _create_user(db, email="stage7-a@example.com")
    _user_b, headers_b = _create_user(db, email="stage7-b@example.com")

    inflow, transfer = _setup_salary_and_split(client, db, user_a, headers_a)

    # 1. Dashboard: strict separation + only successful allocations counted
    dash = client.get("/api/v1/dashboard", headers=headers_a)
    assert dash.status_code == 200, dash.text
    data = dash.json()
    assert data["confirmed_salary_received_minor"] == 10_000_000
    # Wallet allocation (4M) is success; beneficiary transfer (3M) is still pending -> excluded
    assert data["total_allocated_minor"] == 4_000_000
    assert data["total_wallet_balance_minor"] == 4_000_000
    assert data["pending_in_transit_minor"] == 3_000_000
    assert data["remaining_collection_balance_minor"] == 3_000_000
    assert data["salary_account"]["account_number_masked"].startswith("*")

    # 2. Transaction history & masking
    tx_list = client.get("/api/v1/transactions", headers=headers_a)
    assert tx_list.status_code == 200, tx_list.text
    items = tx_list.json()["items"]
    assert len(items) >= 3
    raw_json = tx_list.text
    assert "0123456789" not in raw_json
    assert "******6789" in raw_json

    # 3. Ownership isolation: User B gets 404 on User A's transaction & receipt
    assert (
        client.get(
            f"/api/v1/transactions/{inflow.journal_entry_id}", headers=headers_b
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/transactions/{inflow.journal_entry_id}/receipt", headers=headers_b
        ).status_code
        == 404
    )

    # 4. Pending transfer receipt rejected with 409
    pending_rcp = client.get(
        f"/api/v1/transactions/{transfer.reservation_journal_entry_id}/receipt",
        headers=headers_a,
    )
    assert pending_rcp.status_code == 409

    # 5. Completed transaction receipt (JSON + PDF)
    rcp_json = client.get(
        f"/api/v1/transactions/{inflow.journal_entry_id}/receipt?format=json",
        headers=headers_a,
    )
    assert rcp_json.status_code == 200, rcp_json.text
    assert rcp_json.json()["amount_formatted"] == "NGN 100,000.00"

    rcp_pdf = client.get(
        f"/api/v1/transactions/{inflow.journal_entry_id}/receipt?format=pdf",
        headers=headers_a,
    )
    assert rcp_pdf.status_code == 200
    assert rcp_pdf.headers["content-type"] == "application/pdf"
    assert rcp_pdf.content.startswith(b"%PDF-1.4")
    assert b"%%EOF" in rcp_pdf.content
    assert b"NGN 100,000.00" in rcp_pdf.content

    # 6. Reconciled CSV & PDF statements
    today_iso = date.today().isoformat()
    csv_resp = client.get(
        f"/api/v1/statements?date_from={today_iso}&date_to={today_iso}&format=csv",
        headers=headers_a,
    )
    assert csv_resp.status_code == 200, csv_resp.text
    csv_text = csv_resp.text
    assert "Opening Balance,0,NGN 0.00" in csv_text
    assert 'Total Credits,10000000,"NGN 100,000.00"' in csv_text
    assert 'Total Debits,7000000,"NGN 70,000.00"' in csv_text
    assert 'Closing Balance,3000000,"NGN 30,000.00"' in csv_text
    assert "0123456789" not in csv_text

    pdf_stmt = client.get(
        f"/api/v1/statements?date_from={today_iso}&date_to={today_iso}&format=pdf",
        headers=headers_a,
    )
    assert pdf_stmt.status_code == 200
    assert pdf_stmt.headers["content-type"] == "application/pdf"
    assert pdf_stmt.content.startswith(b"%PDF-1.4")
    assert b"NGN 30,000.00" in pdf_stmt.content
    assert b"0123456789" not in pdf_stmt.content


def test_pdf_text_escaping_and_ascii_safety() -> None:
    pdf_bytes = build_simple_pdf(
        title="Test (Receipt) \\ Escape",
        subtitle="Amount: ₦100,000.00",
        lines=[PdfLine(f"Formatted: {format_minor_currency(10_000_000, 'NGN')}")],
    )
    assert pdf_bytes.startswith(b"%PDF-1.4")
    assert b"Test \\(Receipt\\) \\\\ Escape" in pdf_bytes
    assert b"NGN 100,000.00" in pdf_bytes
    # Non-ASCII Naira glyph must never appear in raw PDF bytes
    assert "₦".encode("utf-8") not in pdf_bytes


def test_transactional_emails_dedupe_and_isolation(db: Session) -> None:
    user, _ = _create_user(db, email="stage7-email@example.com")
    iso_factory = sessionmaker(bind=db.get_bind(), autocommit=False, autoflush=False)
    provider = _RecordingEmailProvider()

    inflow_id = uuid4()
    first = notify_salary_received(
        user_id=user.id,
        recipient_email=user.email,
        first_name=user.first_name,
        inflow_id=inflow_id,
        amount_minor=5_000_000,
        currency="NGN",
        reference="PAYIN-REF-1",
        session_factory=iso_factory,
        email_provider=provider,
    )
    second = notify_salary_received(
        user_id=user.id,
        recipient_email=user.email,
        first_name=user.first_name,
        inflow_id=inflow_id,
        amount_minor=5_000_000,
        currency="NGN",
        reference="PAYIN-REF-1",
        session_factory=iso_factory,
        email_provider=provider,
    )
    assert first is True
    assert second is False
    assert len(provider.sent) == 1
    assert "NGN 50,000.00" in provider.sent[0].subject

    # Disbursement receipt & failed transfer alerts use masked account numbers
    tr_id = uuid4()
    assert (
        notify_disbursement_receipt(
            user_id=user.id,
            recipient_email=user.email,
            first_name=user.first_name,
            transfer_id=tr_id,
            amount_minor=2_000_000,
            currency="NGN",
            beneficiary_name="Landlord",
            account_number_masked="******6789",
            reference="TRF-1",
            session_factory=iso_factory,
            email_provider=provider,
        )
        is True
    )
    assert "******6789" in provider.sent[-1].html

    # Provider failure records status=failed without raising
    failing_provider = _RecordingEmailProvider(fail=True)
    failed_tr_id = uuid4()
    ok = notify_transfer_failed(
        user_id=user.id,
        recipient_email=user.email,
        first_name=user.first_name,
        transfer_id=failed_tr_id,
        amount_minor=1_000_000,
        currency="NGN",
        beneficiary_name="Landlord",
        account_number_masked="******6789",
        failure_reason="Insufficient bank balance",
        session_factory=iso_factory,
        email_provider=failing_provider,
    )
    assert ok is False
    rec = db.scalar(
        select(EmailDelivery).where(
            EmailDelivery.dedupe_key == f"transfer_failed:{failed_tr_id}"
        )
    )
    assert rec is not None
    assert rec.status == EmailDeliveryStatus.FAILED.value

    # Monthly summary helper runs cleanly with 0 inflows
    assert (
        send_monthly_split_summaries(
            "2026-12", session_factory=iso_factory, email_provider=provider
        )
        == 0
    )
