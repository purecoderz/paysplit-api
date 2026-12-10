from datetime import UTC, datetime, timedelta
import json

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import create_access_token, hash_password
from app.models.ledger import LedgerAccount, LedgerAccountType
from app.models.outbound_transfer import (
    OutboundTransfer,
    OutboundTransferStatus,
    build_transfer_idempotency_key,
)
from app.models.salary_account import SalaryAccount
from app.models.split_execution import (
    SplitAllocation,
    SplitAllocationStatus,
    SplitExecution,
    SplitExecutionStatus,
)
from app.models.user import KycStatus, User
from app.ports.payments import (
    NormalizedTransferResult,
    PaymentProviderError,
    TransferStatus,
)
from app.services.ledger import get_account_balance
from app.services.reconciliation import reconcile_pending_transfers
from app.services.transfers import dispatch_pending_transfers_for_execution
from app.tests.fakes import FakePaymentProvider


def _create_verified_user(
    db: Session,
    *,
    email: str,
    kyc_tier: int = 1,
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
        kyc_status=KycStatus.APPROVED.value,
        kyc_tier=kyc_tier,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user_id=user.id, role=user.role)
    return user, {"Authorization": f"Bearer {token}"}


def _payin_payload(
    *, account_number: str, amount_minor: int, event_id: int, reference: str
) -> bytes:
    return json.dumps(
        {
            "event": "charge.success",
            "data": {
                "id": event_id,
                "status": "success",
                "reference": reference,
                "amount": amount_minor,
                "fees": 0,
                "currency": "NGN",
                "channel": "dedicated_nuban",
                "paid_at": "2026-12-09T09:00:00.000Z",
                "authorization": {
                    "channel": "dedicated_nuban",
                    "receiver_bank_account_number": account_number,
                },
            },
        }
    ).encode("utf-8")


def _transfer_webhook_payload(
    *,
    event: str,
    event_id: int,
    reference: str,
    amount_minor: int,
    transfer_code: str = "TRF_test123",
    reason: str | None = None,
) -> bytes:
    data = {
        "id": event_id,
        "reference": reference,
        "amount": amount_minor,
        "currency": "NGN",
        "transfer_code": transfer_code,
    }
    if reason:
        data["reason"] = reason
    return json.dumps({"event": event, "data": data}).encode("utf-8")


def _setup_user_with_beneficiary_rule(
    client: TestClient,
    db: Session,
    *,
    email: str,
    fixed_amount_minor: int,
    kyc_tier: int = 1,
) -> tuple[User, dict[str, str], SalaryAccount]:
    user, headers = _create_verified_user(db, email=email, kyc_tier=kyc_tier)
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    assert prov.status_code == 200
    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    assert salary_account is not None

    ben_resp = client.post(
        "/api/v1/beneficiaries",
        headers=headers,
        json={
            "name": "Mum",
            "category": "family",
            "bank_name": "Guaranty Trust Bank",
            "bank_code": "058",
            "account_number": "0123456789",
            "narration": "Monthly upkeep",
        },
    )
    assert ben_resp.status_code == 201
    ben_id = ben_resp.json()["id"]

    rule_resp = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Send to Mum",
            "beneficiary_id": ben_id,
            "method": "fixed",
            "fixed_amount_minor": fixed_amount_minor,
            "priority": 1,
        },
    )
    assert rule_resp.status_code == 201
    rule_id = rule_resp.json()["id"]
    act = client.post(f"/api/v1/split-rules/{rule_id}/activate", headers=headers)
    assert act.status_code == 200
    return user, headers, salary_account


def test_transfer_webhook_success_settles_ledger_and_never_regresses(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, _headers, salary_account = _setup_user_with_beneficiary_rule(
        client, db, email="settle@example.com", fixed_amount_minor=10_000_00
    )

    # 1. Salary pay-in triggers auto-split + outbound transfer initiation (pending).
    body = _payin_payload(
        account_number=salary_account.account_number,
        amount_minor=50_000_00,
        event_id=9001,
        reference="PAYIN-SETTLE-1",
    )
    resp = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=body,
        headers={
            "content-type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "processed"

    transfer = db.scalar(
        select(OutboundTransfer).where(OutboundTransfer.user_id == user.id)
    )
    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.PENDING.value
    assert len(transfer.idempotency_key) <= 50
    assert transfer.idempotency_key == build_transfer_idempotency_key(
        transfer.split_allocation_id
    )
    assert len(fake_payments.transfer_calls) == 1

    # Duplicate dispatch call must not re-send to provider.
    dispatch_pending_transfers_for_execution(
        db,
        execution_id=transfer.split_execution_id,
        payment_provider=fake_payments,
    )
    assert len(fake_payments.transfer_calls) == 1

    # 2. Transfer success webhook settles transfer_in_transit -> outbound_settlement.
    wh_body = _transfer_webhook_payload(
        event="transfer.success",
        event_id=9002,
        reference=transfer.idempotency_key,
        amount_minor=10_000_00,
    )
    wh_resp = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=wh_body,
        headers={
            "content-type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(wh_body),
        },
    )
    assert wh_resp.status_code == 200
    assert wh_resp.json()["status"] == "processed"

    db.expire_all()
    transfer = db.get(OutboundTransfer, transfer.id)
    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.SUCCESS.value
    assert transfer.settlement_journal_entry_id is not None

    alloc = db.get(SplitAllocation, transfer.split_allocation_id)
    execution = db.get(SplitExecution, transfer.split_execution_id)
    assert alloc is not None and alloc.status == SplitAllocationStatus.SUCCESS.value
    assert execution is not None
    assert execution.status == SplitExecutionStatus.SUCCESSFUL.value
    assert execution.completed_at is not None

    in_transit = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id == user.id,
            LedgerAccount.account_type == LedgerAccountType.TRANSFER_IN_TRANSIT.value,
        )
    )
    assert in_transit is not None
    assert get_account_balance(db, in_transit.id) == 0
    assert get_account_balance(db, salary_account.ledger_account_id) == 40_000_00

    # 3. Late failed/reversed webhook must NEVER regress finalized `success` state.
    late_fail = _transfer_webhook_payload(
        event="transfer.failed",
        event_id=9003,
        reference=transfer.idempotency_key,
        amount_minor=10_000_00,
        reason="late failure",
    )
    late_resp = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=late_fail,
        headers={
            "content-type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(late_fail),
        },
    )
    assert late_resp.status_code == 200
    assert late_resp.json()["status"] == "duplicate"

    db.expire_all()
    transfer = db.get(OutboundTransfer, transfer.id)
    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.SUCCESS.value
    assert transfer.reversal_journal_entry_id is None


def test_transfer_webhook_failure_reverses_ledger_and_recomputes_execution(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, _headers, salary_account = _setup_user_with_beneficiary_rule(
        client, db, email="reverse@example.com", fixed_amount_minor=15_000_00
    )

    body = _payin_payload(
        account_number=salary_account.account_number,
        amount_minor=50_000_00,
        event_id=9101,
        reference="PAYIN-REV-1",
    )
    assert (
        client.post(
            "/api/v1/webhooks/payments/paystack",
            content=body,
            headers={
                "content-type": "application/json",
                "x-paystack-signature": fake_payments.sign_webhook(body),
            },
        ).status_code
        == 200
    )

    transfer = db.scalar(
        select(OutboundTransfer).where(OutboundTransfer.user_id == user.id)
    )
    assert transfer is not None
    assert get_account_balance(db, salary_account.ledger_account_id) == 35_000_00

    # Transfer failed webhook -> compensating reversal transfer_in_transit -> user_salary.
    fail_body = _transfer_webhook_payload(
        event="transfer.failed",
        event_id=9102,
        reference=transfer.idempotency_key,
        amount_minor=15_000_00,
        reason="Insufficient settlement balance",
    )
    resp = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=fail_body,
        headers={
            "content-type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(fail_body),
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "processed"

    db.expire_all()
    transfer = db.get(OutboundTransfer, transfer.id)
    alloc = db.get(SplitAllocation, transfer.split_allocation_id)
    execution = db.get(SplitExecution, transfer.split_execution_id)

    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.REVERSED.value
    assert transfer.reversal_journal_entry_id is not None
    assert alloc is not None and alloc.status == SplitAllocationStatus.FAILED.value
    assert execution is not None
    assert execution.status == SplitExecutionStatus.FAILED.value
    assert execution.completed_at is not None
    assert execution.total_beneficiary_allocated_minor == 0
    assert execution.remaining_amount_minor == 50_000_00

    # Salary balance restored in full!
    assert get_account_balance(db, salary_account.ledger_account_id) == 50_000_00


def test_reconcile_before_retry_settles_without_resending_when_provider_succeeded(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, _headers, salary_account = _setup_user_with_beneficiary_rule(
        client, db, email="reconcile@example.com", fixed_amount_minor=10_000_00
    )

    # Simulate network timeout on initial initiate_transfer -> marks `retrying`.
    fake_payments.next_initiate_error = PaymentProviderError(
        "Read timeout", retryable=True
    )
    body = _payin_payload(
        account_number=salary_account.account_number,
        amount_minor=30_000_00,
        event_id=9201,
        reference="PAYIN-RECON-1",
    )
    assert (
        client.post(
            "/api/v1/webhooks/payments/paystack",
            content=body,
            headers={
                "content-type": "application/json",
                "x-paystack-signature": fake_payments.sign_webhook(body),
            },
        ).status_code
        == 200
    )

    transfer = db.scalar(
        select(OutboundTransfer).where(OutboundTransfer.user_id == user.id)
    )
    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.RETRYING.value
    assert transfer.retry_count == 1
    assert len(fake_payments.transfer_calls) == 1

    # Suppose the provider actually processed it despite the timeout!
    fake_payments.transfers[transfer.idempotency_key] = NormalizedTransferResult(
        provider="paystack",
        idempotency_key=transfer.idempotency_key,
        status=TransferStatus.SUCCESS,
        provider_transfer_code="TRF_already_done",
        provider_reference=transfer.idempotency_key,
        amount_minor=10_000_00,
        currency="NGN",
    )

    # Run reconciliation after next_retry_at -> must call get_transfer_status and settle WITHOUT re-sending!
    future_now = datetime.now(UTC) + timedelta(minutes=5)
    summary = reconcile_pending_transfers(
        db, payment_provider=fake_payments, now=future_now
    )
    assert summary.checked == 1
    assert summary.settled == 1
    assert len(fake_payments.status_calls) == 1
    assert len(fake_payments.transfer_calls) == 1  # NOT re-sent!

    db.expire_all()
    transfer = db.get(OutboundTransfer, transfer.id)
    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.SUCCESS.value


def test_daily_tier_limit_enforced_in_user_timezone(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    # Tier 1: max_single_transfer = 500,000 NGN, max_daily_disbursement = 1,000,000 NGN.
    user, headers, salary_account = _setup_user_with_beneficiary_rule(
        client, db, email="limits@example.com", fixed_amount_minor=50_000_000, kyc_tier=1
    )

    # First 2 pay-ins (2 x 500,000 NGN = 1,000,000 NGN) succeed (pending counts toward daily limit).
    for idx in (1, 2):
        body = _payin_payload(
            account_number=salary_account.account_number,
            amount_minor=50_000_000,
            event_id=9300 + idx,
            reference=f"PAYIN-LIM-{idx}",
        )
        assert (
            client.post(
                "/api/v1/webhooks/payments/paystack",
                content=body,
                headers={
                    "content-type": "application/json",
                    "x-paystack-signature": fake_payments.sign_webhook(body),
                },
            ).status_code
            == 200
        )

    # Third pay-in of 500,000 NGN must skip the beneficiary rule due to daily limit!
    body3 = _payin_payload(
        account_number=salary_account.account_number,
        amount_minor=50_000_000,
        event_id=9303,
        reference="PAYIN-LIM-3",
    )
    assert (
        client.post(
            "/api/v1/webhooks/payments/paystack",
            content=body3,
            headers={
                "content-type": "application/json",
                "x-paystack-signature": fake_payments.sign_webhook(body3),
            },
        ).status_code
        == 200
    )

    executions = list(
        db.scalars(
            select(SplitExecution)
            .where(SplitExecution.user_id == user.id)
            .order_by(SplitExecution.created_at.asc())
        ).all()
    )
    assert len(executions) == 3
    third_allocs = list(
        db.scalars(
            select(SplitAllocation).where(
                SplitAllocation.split_execution_id == executions[2].id
            )
        ).all()
    )
    assert len(third_allocs) == 1
    assert third_allocs[0].status == SplitAllocationStatus.SKIPPED.value
    assert third_allocs[0].skip_or_fail_reason == "daily_disbursement_limit_exceeded"
