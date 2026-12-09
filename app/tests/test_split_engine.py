from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
from uuid import UUID

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import create_access_token, hash_password
from app.models.beneficiary import Beneficiary
from app.models.ledger import LedgerAccount, LedgerAccountType
from app.models.salary_account import SalaryAccount
from app.models.salary_inflow import SalaryInflow
from app.models.split_execution import (
    SplitAllocation,
    SplitAllocationStatus,
    SplitExecution,
    SplitExecutionStatus,
    SplitTriggerType,
)
from app.models.user import KycStatus, User
from app.models.wallet import Wallet
from app.services.ledger import get_account_balance
from app.services.split_engine import execute_manual_split
from app.tests.conftest import TestingSessionLocal
from app.tests.fakes import FakePaymentProvider


def _create_user(
    db: Session,
    *,
    email: str,
    kyc_status: KycStatus = KycStatus.APPROVED,
    kyc_tier: int | None = None,
) -> tuple[User, dict[str, str]]:
    tier = kyc_tier if kyc_tier is not None else (1 if kyc_status == KycStatus.APPROVED else 0)
    user = User(
        email=email,
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ada",
        last_name="Lovelace",
        email_verified_at=datetime.now(UTC),
        country="NG",
        phone_number="+2348012345678",
        timezone="Africa/Lagos",
        kyc_status=kyc_status.value,
        kyc_tier=tier,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user_id=user.id, role=user.role)
    return user, {"Authorization": f"Bearer {token}"}


def _payin_payload(
    *,
    account_number: str,
    amount_minor: int,
    event_id: int,
    reference: str,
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
                "metadata": {"is_admin_test": False},
            },
        }
    ).encode("utf-8")


def _provision_and_credit(
    client: TestClient,
    fake_payments: FakePaymentProvider,
    headers: dict[str, str],
    *,
    amount_minor: int,
    event_id: int,
    reference: str,
) -> tuple[str, dict]:
    prov = client.post("/api/v1/salary-account/provision", headers=headers)
    assert prov.status_code in (200, 201), prov.text
    account_number = prov.json()["account_number"]

    raw = _payin_payload(
        account_number=account_number,
        amount_minor=amount_minor,
        event_id=event_id,
        reference=reference,
    )
    wh = client.post(
        "/api/v1/webhooks/payments/paystack",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": fake_payments.sign_webhook(raw),
        },
    )
    assert wh.status_code == 200, wh.text
    return account_number, wh.json()


def _create_wallet_rule(
    client: TestClient,
    headers: dict[str, str],
    *,
    wallet_name: str,
    rule_name: str,
    method: str,
    priority: int,
    fixed_amount_minor: int | None = None,
    percentage_bps: int | None = None,
    activate: bool = True,
) -> tuple[str, str]:
    w = client.post(
        "/api/v1/wallets",
        headers=headers,
        json={"name": wallet_name, "category": "savings"},
    )
    assert w.status_code == 201, w.text
    wallet_id = w.json()["id"]

    payload: dict = {
        "name": rule_name,
        "wallet_id": wallet_id,
        "method": method,
        "priority": priority,
    }
    if fixed_amount_minor is not None:
        payload["fixed_amount_minor"] = fixed_amount_minor
    if percentage_bps is not None:
        payload["percentage_bps"] = percentage_bps

    r = client.post("/api/v1/split-rules", headers=headers, json=payload)
    assert r.status_code == 201, r.text
    rule_id = r.json()["id"]
    if activate:
        act = client.post(f"/api/v1/split-rules/{rule_id}/activate", headers=headers)
        assert act.status_code == 200, act.text
    return wallet_id, rule_id


def _create_beneficiary_rule(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    account_number: str,
    rule_name: str,
    method: str,
    priority: int,
    fixed_amount_minor: int | None = None,
    percentage_bps: int | None = None,
    activate: bool = True,
) -> tuple[str, str]:
    b = client.post(
        "/api/v1/beneficiaries",
        headers=headers,
        json={
            "name": name,
            "category": "family",
            "bank_name": "GTBank",
            "bank_code": "058",
            "account_number": account_number,
        },
    )
    assert b.status_code == 201, b.text
    beneficiary_id = b.json()["id"]

    payload: dict = {
        "name": rule_name,
        "beneficiary_id": beneficiary_id,
        "method": method,
        "priority": priority,
    }
    if fixed_amount_minor is not None:
        payload["fixed_amount_minor"] = fixed_amount_minor
    if percentage_bps is not None:
        payload["percentage_bps"] = percentage_bps

    r = client.post("/api/v1/split-rules", headers=headers, json=payload)
    assert r.status_code == 201, r.text
    rule_id = r.json()["id"]
    if activate:
        act = client.post(f"/api/v1/split-rules/{rule_id}/activate", headers=headers)
        assert act.status_code == 200, act.text
    return beneficiary_id, rule_id


def test_auto_split_priority_original_salary_base_floor_rounding_and_remainder(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, headers = _create_user(db, email="auto_split@example.com")

    # Priority 1: Fixed 100,000 kobo (NGN 1,000)
    w1_id, _ = _create_wallet_rule(
        client,
        headers,
        wallet_name="Rent",
        rule_name="Rent Fixed",
        method="fixed",
        fixed_amount_minor=100_000,
        priority=1,
    )
    # Priority 2: 33.33% of ORIGINAL salary (not shrinking balance!), floor rounded
    w2_id, _ = _create_wallet_rule(
        client,
        headers,
        wallet_name="Savings",
        rule_name="Savings Pct",
        method="percentage",
        percentage_bps=3333,
        priority=2,
    )

    # Salary = 600,001 kobo -> Fixed = 100,000; Pct = (600,001 * 3333) // 10_000 = 199,980
    # Total allocated = 299,980; Remainder = 300,021
    _, wh = _provision_and_credit(
        client,
        fake_payments,
        headers,
        amount_minor=600_001,
        event_id=4001,
        reference="PSK_AUTO_001",
    )
    assert wh["status"] == "processed"

    splits = client.get("/api/v1/splits", headers=headers)
    assert splits.status_code == 200
    assert splits.json()["total"] == 1
    exec_id = splits.json()["items"][0]["id"]

    detail = client.get(f"/api/v1/splits/{exec_id}", headers=headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["trigger_type"] == "automatic"
    assert body["status"] == "successful"
    assert body["completed_at"] is not None
    assert body["source_amount_minor"] == 600_001
    assert body["total_wallet_allocated_minor"] == 299_980
    assert body["total_beneficiary_allocated_minor"] == 0
    assert body["remaining_amount_minor"] == 300_021
    assert [a["allocated_amount_minor"] for a in body["allocations"]] == [
        100_000,
        199_980,
    ]

    # Verify derived ledger balances match
    w1 = db.get(Wallet, UUID(w1_id))
    w2 = db.get(Wallet, UUID(w2_id))
    sa = db.scalar(select(SalaryAccount).where(SalaryAccount.user_id == user.id))
    assert w1 is not None and w2 is not None and sa is not None
    assert get_account_balance(db, w1.ledger_account_id) == 100_000
    assert get_account_balance(db, w2.ledger_account_id) == 199_980
    assert get_account_balance(db, sa.ledger_account_id) == 300_021


def test_insufficient_funds_skips_and_continues_plus_zero_kobo_guard(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _user, headers = _create_user(db, email="skip_rules@example.com")

    # Priority 1: 0.01% (1 bps) on 500 kobo -> floor(500 * 1 / 10000) == 0 -> skipped (rounded_to_zero)
    _create_wallet_rule(
        client,
        headers,
        wallet_name="Micro",
        rule_name="Micro Pct",
        method="percentage",
        percentage_bps=1,
        priority=1,
    )
    # Priority 2: Fixed 400 kobo -> succeeds (remaining = 100)
    _create_wallet_rule(
        client,
        headers,
        wallet_name="Main",
        rule_name="Main Fixed",
        method="fixed",
        fixed_amount_minor=400,
        priority=2,
    )
    # Priority 3: Fixed 250 kobo > remaining 100 -> skipped (insufficient_funds)
    _create_wallet_rule(
        client,
        headers,
        wallet_name="TooBig",
        rule_name="TooBig Fixed",
        method="fixed",
        fixed_amount_minor=250,
        priority=3,
    )
    # Priority 4: Fixed 80 kobo <= remaining 100 -> succeeds (remaining = 20)
    _create_wallet_rule(
        client,
        headers,
        wallet_name="Small",
        rule_name="Small Fixed",
        method="fixed",
        fixed_amount_minor=80,
        priority=4,
    )

    _provision_and_credit(
        client,
        fake_payments,
        headers,
        amount_minor=500,
        event_id=4002,
        reference="PSK_SKIP_001",
    )

    splits = client.get("/api/v1/splits", headers=headers).json()
    exec_id = splits["items"][0]["id"]
    detail = client.get(f"/api/v1/splits/{exec_id}", headers=headers).json()

    assert detail["status"] == "partially_completed"
    assert detail["total_wallet_allocated_minor"] == 480
    assert detail["remaining_amount_minor"] == 20
    allocs = detail["allocations"]
    assert [(a["rule_name_snapshot"], a["status"], a["skip_or_fail_reason"], a["requested_amount_minor"], a["available_before_minor"], a["allocated_amount_minor"]) for a in allocs] == [
        ("Micro Pct", "skipped", "rounded_to_zero", 0, 500, 0),
        ("Main Fixed", "success", None, 400, 500, 400),
        ("TooBig Fixed", "skipped", "insufficient_funds", 250, 100, 0),
        ("Small Fixed", "success", None, 80, 100, 80),
    ]


def test_beneficiary_allocation_reserves_in_transit_and_sets_execution_pending(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, headers = _create_user(db, email="beneficiary_split@example.com")
    _create_wallet_rule(
        client,
        headers,
        wallet_name="Emergency",
        rule_name="Emergency Wallet",
        method="fixed",
        fixed_amount_minor=100_000,
        priority=1,
    )
    _create_beneficiary_rule(
        client,
        headers,
        name="Mum",
        account_number="0123456789",
        rule_name="Mum Allowance",
        method="fixed",
        fixed_amount_minor=150_000,
        priority=2,
    )

    _provision_and_credit(
        client,
        fake_payments,
        headers,
        amount_minor=400_000,
        event_id=4003,
        reference="PSK_BEN_001",
    )

    exec_id = client.get("/api/v1/splits", headers=headers).json()["items"][0]["id"]
    detail = client.get(f"/api/v1/splits/{exec_id}", headers=headers).json()

    # Any pending beneficiary allocation -> overall status must be "pending"
    assert detail["status"] == "pending"
    assert detail["completed_at"] is None
    assert detail["total_wallet_allocated_minor"] == 100_000
    assert detail["total_beneficiary_allocated_minor"] == 150_000
    assert detail["remaining_amount_minor"] == 150_000
    assert [a["status"] for a in detail["allocations"]] == ["success", "pending"]

    transit = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id == user.id,
            LedgerAccount.account_type == LedgerAccountType.TRANSFER_IN_TRANSIT.value,
        )
    )
    assert transit is not None
    assert get_account_balance(db, transit.id) == 150_000


def test_run_now_preview_execute_idempotency_and_zero_funds_409(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    _user, headers = _create_user(db, email="manual_run@example.com")

    # Credit salary BEFORE any active rules exist -> no auto-split runs
    _provision_and_credit(
        client,
        fake_payments,
        headers,
        amount_minor=300_000,
        event_id=4004,
        reference="PSK_MAN_001",
    )
    assert client.get("/api/v1/splits", headers=headers).json()["total"] == 0

    # Preview with no active rules -> can_execute=False
    prev0 = client.post("/api/v1/splits/run-now/preview", headers=headers)
    assert prev0.status_code == 200
    assert prev0.json()["can_execute"] is False

    # Create active rule for 100% (10000 bps)
    _create_wallet_rule(
        client,
        headers,
        wallet_name="AllIn",
        rule_name="All In",
        method="percentage",
        percentage_bps=10_000,
        priority=1,
    )

    prev1 = client.post("/api/v1/splits/run-now/preview", headers=headers)
    assert prev1.status_code == 200
    assert prev1.json()["can_execute"] is True
    assert prev1.json()["source_amount_minor"] == 300_000
    assert prev1.json()["expected_wallet_allocated_minor"] == 300_000
    assert prev1.json()["expected_remaining_minor"] == 0
    assert prev1.json()["expected_status"] == "successful"

    # Execute Run Now with Idempotency-Key
    run1 = client.post(
        "/api/v1/splits/run-now",
        headers={**headers, "Idempotency-Key": "run-key-1"},
    )
    assert run1.status_code == 201, run1.text
    exec_id = run1.json()["id"]
    assert run1.json()["trigger_type"] == "manual"
    assert run1.json()["total_wallet_allocated_minor"] == 300_000

    # Replay same Idempotency-Key -> returns same execution
    run1_replay = client.post(
        "/api/v1/splits/run-now",
        headers={**headers, "Idempotency-Key": "run-key-1"},
    )
    assert run1_replay.status_code == 201
    assert run1_replay.json()["id"] == exec_id

    # New Idempotency-Key with 0 unallocated funds -> 409 Conflict (no row inserted)
    run2 = client.post(
        "/api/v1/splits/run-now",
        headers={**headers, "Idempotency-Key": "run-key-2"},
    )
    assert run2.status_code == 409
    assert client.get("/api/v1/splits", headers=headers).json()["total"] == 1


def test_concurrent_run_now_never_double_allocates(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, headers = _create_user(db, email="concurrent_run@example.com")
    _provision_and_credit(
        client,
        fake_payments,
        headers,
        amount_minor=200_000,
        event_id=4005,
        reference="PSK_CONC_001",
    )
    _create_wallet_rule(
        client,
        headers,
        wallet_name="Vault",
        rule_name="Vault Full",
        method="fixed",
        fixed_amount_minor=200_000,
        priority=1,
    )

    def _attempt(key: str) -> str:
        session = TestingSessionLocal()
        try:
            u = session.get(User, user.id)
            assert u is not None
            execute_manual_split(session, user=u, idempotency_key=key)
            return "ok"
        except HTTPException as exc:
            return f"http_{exc.status_code}"
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(
            [
                pool.submit(_attempt, "conc-key-a").result(),
                pool.submit(_attempt, "conc-key-b").result(),
            ]
        )

    assert results == ["http_409", "ok"]
    db.expire_all()
    count = db.scalar(
        select(func.count())
        .select_from(SplitExecution)
        .where(SplitExecution.user_id == user.id)
    )
    assert count == 1


def test_db_partial_unique_index_blocks_second_auto_split_and_snapshots_survive_rule_edits(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    user, headers = _create_user(db, email="snapshot_user@example.com")
    _other_user, other_headers = _create_user(db, email="other_user@example.com")
    _unverified, unverified_headers = _create_user(
        db, email="unverified_split@example.com", kyc_status=KycStatus.NOT_STARTED
    )

    # KYC gate blocks Run Now and preview
    assert (
        client.post(
            "/api/v1/splits/run-now/preview", headers=unverified_headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/splits/run-now",
            headers={**unverified_headers, "Idempotency-Key": "k1"},
        ).status_code
        == 403
    )

    _, rule_id = _create_wallet_rule(
        client,
        headers,
        wallet_name="House",
        rule_name="Original Rule Name",
        method="fixed",
        fixed_amount_minor=50_000,
        priority=3,
    )
    _provision_and_credit(
        client,
        fake_payments,
        headers,
        amount_minor=100_000,
        event_id=4006,
        reference="PSK_SNAP_001",
    )

    exec_id = client.get("/api/v1/splits", headers=headers).json()["items"][0]["id"]

    # Cross-user isolation returns 404
    assert (
        client.get(f"/api/v1/splits/{exec_id}", headers=other_headers).status_code
        == 404
    )

    # Edit rule after execution -> snapshot must remain unchanged
    patch = client.patch(
        f"/api/v1/split-rules/{rule_id}",
        headers=headers,
        json={"name": "Renamed Rule", "fixed_amount_minor": 99_000, "priority": 9},
    )
    assert patch.status_code == 200
    detail = client.get(f"/api/v1/splits/{exec_id}", headers=headers).json()
    alloc = detail["allocations"][0]
    assert alloc["rule_name_snapshot"] == "Original Rule Name"
    assert alloc["allocation_value_snapshot"] == 50_000
    assert alloc["priority_snapshot"] == 3

    # DB partial unique index blocks a second automatic SplitExecution for the same inflow
    inflow = db.scalar(select(SalaryInflow).where(SalaryInflow.user_id == user.id))
    assert inflow is not None
    dup_auto = SplitExecution(
        reference="SPL-DUP-AUTO-TEST",
        idempotency_key="dup-auto-test-key",
        user_id=user.id,
        salary_inflow_id=inflow.id,
        pay_cycle=inflow.pay_cycle,
        currency="NGN",
        trigger_type=SplitTriggerType.AUTOMATIC.value,
        source_amount_minor=100_000,
        total_wallet_allocated_minor=0,
        total_beneficiary_allocated_minor=0,
        remaining_amount_minor=100_000,
        status=SplitExecutionStatus.FAILED.value,
    )
    db.add(dup_auto)
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()
