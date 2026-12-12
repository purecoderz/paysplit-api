from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import create_access_token, hash_password
from app.models.audit_log import AuditLog
from app.models.beneficiary import Beneficiary
from app.models.ledger import LedgerAccountType, PostingDirection
from app.models.split_rule import SplitRule, SplitRuleMethod, SplitRuleStatus
from app.models.user import KycStatus, User
from app.models.wallet import Wallet
from app.services.ledger import (
    PostingLine,
    get_or_create_system_account,
    post_transaction,
)


def _create_user_and_headers(
    db: Session,
    *,
    email: str,
    kyc_approved: bool = False,
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=hash_password("StrongPass123"),
        first_name="Test",
        last_name="User",
        email_verified_at=datetime.now(UTC),
        kyc_status=KycStatus.APPROVED.value if kyc_approved else KycStatus.NOT_STARTED.value,
        kyc_tier=1 if kyc_approved else 0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user.id, user.role)
    return user, {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Wallets: ledger-derived balance, progress, unique names, delete guards
# ---------------------------------------------------------------------------


def test_wallet_crud_derived_balance_progress_and_delete_guards(
    client: TestClient, db: Session
) -> None:
    user, headers = _create_user_and_headers(db, email="wallet-owner@example.com")

    # Create wallet with target -> provisions ledger account in same transaction.
    res = client.post(
        "/api/v1/wallets",
        json={
            "name": "Rent Savings",
            "category": "rent",
            "description": "Annual house rent",
            "target_minor": 1_000_000,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    wallet_data = res.json()
    wallet_id = wallet_data["id"]
    assert wallet_data["balance_minor"] == 0
    assert wallet_data["target_progress_pct"] == 0.0
    assert wallet_data["linked_rule"] is None

    # Duplicate name (case-insensitive) rejected with 409.
    dup = client.post(
        "/api/v1/wallets",
        json={"name": "rent savings", "category": "rent"},
        headers=headers,
    )
    assert dup.status_code == 409

    # Credit the wallet's ledger account and confirm derived balance + progress %.
    wallet_row = db.get(Wallet, wallet_id)
    assert wallet_row is not None
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    post_transaction(
        db,
        idempotency_key="fund-wallet-1",
        reference="FUND-W-1",
        currency="NGN",
        description="Credit wallet",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 250_000),
            PostingLine(wallet_row.ledger_account_id, PostingDirection.CREDIT, 250_000),
        ],
    )
    db.commit()

    detail = client.get(f"/api/v1/wallets/{wallet_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["balance_minor"] == 250_000
    assert detail.json()["target_progress_pct"] == 25.0

    # Deleting a wallet with balance > 0 must return 409.
    del_funded = client.delete(f"/api/v1/wallets/{wallet_id}", headers=headers)
    assert del_funded.status_code == 409

    # Create an empty wallet, attach a rule, and confirm deleting wallet returns 409.
    w2 = client.post(
        "/api/v1/wallets",
        json={"name": "Emergency", "category": "emergency"},
        headers=headers,
    ).json()
    rule = client.post(
        "/api/v1/split-rules",
        json={
            "name": "Emergency rule",
            "wallet_id": w2["id"],
            "method": "fixed",
            "fixed_amount_minor": 50_000,
            "priority": 1,
        },
        headers=headers,
    ).json()

    # GET /wallets includes linked_rule and derived balance.
    listed = client.get("/api/v1/wallets", headers=headers).json()
    by_id = {w["id"]: w for w in listed}
    assert by_id[w2["id"]]["linked_rule"]["id"] == rule["id"]
    assert by_id[wallet_id]["balance_minor"] == 250_000

    # Delete blocked while linked rule exists.
    assert client.delete(f"/api/v1/wallets/{w2['id']}", headers=headers).status_code == 409

    # Delete rule -> now deleting empty wallet succeeds (204), and name can be reused.
    assert client.delete(f"/api/v1/split-rules/{rule['id']}", headers=headers).status_code == 204
    assert client.delete(f"/api/v1/wallets/{w2['id']}", headers=headers).status_code == 204
    assert client.get(f"/api/v1/wallets/{w2['id']}", headers=headers).status_code == 404

    reused = client.post(
        "/api/v1/wallets",
        json={"name": "Emergency", "category": "emergency"},
        headers=headers,
    )
    assert reused.status_code == 201


# ---------------------------------------------------------------------------
# Beneficiaries: masking, linked_rule on detail, delete guard
# ---------------------------------------------------------------------------


def test_beneficiary_crud_masking_and_delete_guard(
    client: TestClient, db: Session
) -> None:
    _, headers = _create_user_and_headers(db, email="benef-owner@example.com")

    # Bad account number (not 10 digits) rejected with 422.
    bad = client.post(
        "/api/v1/beneficiaries",
        json={
            "name": "Mom",
            "category": "family",
            "bank_name": "GTBank",
            "bank_code": "058",
            "account_number": "12345",
        },
        headers=headers,
    )
    assert bad.status_code == 422

    created = client.post(
        "/api/v1/beneficiaries",
        json={
            "name": "Mom",
            "category": "family",
            "bank_name": "GTBank",
            "bank_code": "058",
            "account_number": "0123457890",
            "narration": "Monthly upkeep",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    b = created.json()
    assert b["account_number_masked"] == "******7890"
    assert "account_number" not in b
    assert "0123457890" not in created.text

    # List also masks account number.
    listed = client.get("/api/v1/beneficiaries", headers=headers)
    assert listed.status_code == 200
    assert "0123457890" not in listed.text
    assert listed.json()[0]["account_number_masked"] == "******7890"

    # Link a rule -> detail returns linked_rule, delete returns 409.
    rule = client.post(
        "/api/v1/split-rules",
        json={
            "name": "Mom allowance",
            "beneficiary_id": b["id"],
            "method": "percentage",
            "percentage_bps": 1500,
            "priority": 2,
        },
        headers=headers,
    ).json()

    detail = client.get(f"/api/v1/beneficiaries/{b['id']}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["linked_rule"]["id"] == rule["id"]
    assert "0123457890" not in detail.text

    assert client.delete(f"/api/v1/beneficiaries/{b['id']}", headers=headers).status_code == 409
    assert client.delete(f"/api/v1/split-rules/{rule['id']}", headers=headers).status_code == 204
    assert client.delete(f"/api/v1/beneficiaries/{b['id']}", headers=headers).status_code == 204


# ---------------------------------------------------------------------------
# Split rules: 1-per-destination, DB CHECKs, PATCH status block, KYC gate, 10000 bps cap
# ---------------------------------------------------------------------------


def test_duplicate_destination_rule_rejected_by_api_and_db(
    client: TestClient, db: Session
) -> None:
    user, headers = _create_user_and_headers(db, email="dup-rule@example.com")
    wallet = client.post(
        "/api/v1/wallets",
        json={"name": "Savings", "category": "savings"},
        headers=headers,
    ).json()

    r1 = client.post(
        "/api/v1/split-rules",
        json={
            "name": "Rule 1",
            "wallet_id": wallet["id"],
            "method": "fixed",
            "fixed_amount_minor": 100_000,
            "priority": 1,
        },
        headers=headers,
    )
    assert r1.status_code == 201

    # Second rule for same wallet returns 409.
    r2 = client.post(
        "/api/v1/split-rules",
        json={
            "name": "Rule 2",
            "wallet_id": wallet["id"],
            "method": "percentage",
            "percentage_bps": 1000,
            "priority": 2,
        },
        headers=headers,
    )
    assert r2.status_code == 409
    assert "reconfigure" in r2.json()["detail"].lower()

    # Postgres partial unique index also rejects direct DB insert.
    db.add(
        SplitRule(
            user_id=user.id,
            name="Raw duplicate",
            wallet_id=wallet["id"],
            method=SplitRuleMethod.FIXED.value,
            fixed_amount_minor=50_000,
            priority=3,
            status=SplitRuleStatus.DRAFT.value,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_split_rule_db_check_constraints(client: TestClient, db: Session) -> None:
    user, headers = _create_user_and_headers(db, email="checks@example.com")
    w = client.post(
        "/api/v1/wallets",
        json={"name": "CheckWallet", "category": "savings"},
        headers=headers,
    ).json()
    b = client.post(
        "/api/v1/beneficiaries",
        json={
            "name": "CheckBenef",
            "category": "other",
            "bank_name": "Access",
            "bank_code": "044",
            "account_number": "1122334455",
        },
        headers=headers,
    ).json()

    # Both destinations set -> rejected by DB CHECK.
    db.add(
        SplitRule(
            user_id=user.id,
            name="Both dest",
            wallet_id=w["id"],
            beneficiary_id=b["id"],
            method=SplitRuleMethod.FIXED.value,
            fixed_amount_minor=10_000,
            priority=1,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # Neither destination set -> rejected by DB CHECK.
    db.add(
        SplitRule(
            user_id=user.id,
            name="No dest",
            wallet_id=None,
            beneficiary_id=None,
            method=SplitRuleMethod.FIXED.value,
            fixed_amount_minor=10_000,
            priority=1,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # Zero fixed_amount_minor -> rejected by DB CHECK.
    db.add(
        SplitRule(
            user_id=user.id,
            name="Zero fixed",
            wallet_id=w["id"],
            method=SplitRuleMethod.FIXED.value,
            fixed_amount_minor=0,
            priority=1,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # Negative fixed_amount_minor -> rejected by DB CHECK.
    db.add(
        SplitRule(
            user_id=user.id,
            name="Neg fixed",
            wallet_id=w["id"],
            method=SplitRuleMethod.FIXED.value,
            fixed_amount_minor=-500,
            priority=1,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # Percentage > 10000 -> rejected by DB CHECK.
    db.add(
        SplitRule(
            user_id=user.id,
            name="Over 100 pct",
            wallet_id=w["id"],
            method=SplitRuleMethod.PERCENTAGE.value,
            percentage_bps=10_001,
            priority=1,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_kyc_gate_patch_status_forbid_and_target_validation(
    client: TestClient, db: Session
) -> None:
    user, headers = _create_user_and_headers(
        db, email="unverified-kyc@example.com", kyc_approved=False
    )

    w = client.post(
        "/api/v1/wallets",
        json={"name": "Travel", "category": "travel"},
        headers=headers,
    ).json()

    # Creating a draft rule succeeds before KYC approval.
    r = client.post(
        "/api/v1/split-rules",
        json={
            "name": "Travel draft",
            "wallet_id": w["id"],
            "method": "percentage",
            "percentage_bps": 2000,
            "priority": 1,
        },
        headers=headers,
    )
    assert r.status_code == 201
    rule_id = r.json()["id"]
    assert r.json()["status"] == "draft"

    # PATCH must reject `status` so unverified users cannot bypass KycApprovedUser.
    patch_status = client.patch(
        f"/api/v1/split-rules/{rule_id}",
        json={"status": "active"},
        headers=headers,
    )
    assert patch_status.status_code == 422

    # Activate and resume both return 403 while KYC is not approved.
    assert client.post(f"/api/v1/split-rules/{rule_id}/activate", headers=headers).status_code == 403
    assert client.post(f"/api/v1/split-rules/{rule_id}/resume", headers=headers).status_code == 403

    # Soft-deleted destination cannot be targeted by a new rule (404).
    w_del = client.post(
        "/api/v1/wallets",
        json={"name": "DeletedWallet", "category": "other"},
        headers=headers,
    ).json()
    assert client.delete(f"/api/v1/wallets/{w_del['id']}", headers=headers).status_code == 204
    bad_target = client.post(
        "/api/v1/split-rules",
        json={
            "name": "Attach to deleted",
            "wallet_id": w_del["id"],
            "method": "fixed",
            "fixed_amount_minor": 10_000,
            "priority": 1,
        },
        headers=headers,
    )
    assert bad_target.status_code == 404

    # Approve KYC -> activate, pause, resume now succeed.
    db_user = db.get(User, user.id)
    assert db_user is not None
    db_user.kyc_status = KycStatus.APPROVED.value
    db_user.kyc_tier = 1
    db.commit()

    act = client.post(f"/api/v1/split-rules/{rule_id}/activate", headers=headers)
    assert act.status_code == 200
    assert act.json()["status"] == "active"

    paused = client.post(f"/api/v1/split-rules/{rule_id}/pause", headers=headers)
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"

    # Revoke KYC -> resume must be blocked with 403.
    db_user.kyc_status = KycStatus.REVERIFICATION_REQUIRED.value
    db_user.kyc_tier = 0
    db.commit()
    assert client.post(f"/api/v1/split-rules/{rule_id}/resume", headers=headers).status_code == 403


def test_percentage_cap_enforced_on_activate_resume_and_active_patch(
    client: TestClient, db: Session
) -> None:
    _, headers = _create_user_and_headers(
        db, email="pct-cap@example.com", kyc_approved=True
    )

    w1 = client.post("/api/v1/wallets", json={"name": "W1", "category": "savings"}, headers=headers).json()
    w2 = client.post("/api/v1/wallets", json={"name": "W2", "category": "rent"}, headers=headers).json()
    w3 = client.post("/api/v1/wallets", json={"name": "W3", "category": "bills"}, headers=headers).json()

    r1 = client.post(
        "/api/v1/split-rules",
        json={"name": "R1", "wallet_id": w1["id"], "method": "percentage", "percentage_bps": 6000, "priority": 1},
        headers=headers,
    ).json()
    r2 = client.post(
        "/api/v1/split-rules",
        json={"name": "R2", "wallet_id": w2["id"], "method": "percentage", "percentage_bps": 4000, "priority": 2},
        headers=headers,
    ).json()
    r3 = client.post(
        "/api/v1/split-rules",
        json={"name": "R3", "wallet_id": w3["id"], "method": "percentage", "percentage_bps": 1000, "priority": 3},
        headers=headers,
    ).json()

    # 6000 + 4000 = 10000 bps -> both activate cleanly.
    assert client.post(f"/api/v1/split-rules/{r1['id']}/activate", headers=headers).status_code == 200
    assert client.post(f"/api/v1/split-rules/{r2['id']}/activate", headers=headers).status_code == 200

    # Activating R3 (+1000 = 11000 bps) must be rejected (400).
    assert client.post(f"/api/v1/split-rules/{r3['id']}/activate", headers=headers).status_code == 400

    # PATCH on active R2 raising 4000 -> 4500 (total 10500) must be rejected (400).
    assert (
        client.patch(
            f"/api/v1/split-rules/{r2['id']}",
            json={"percentage_bps": 4500},
            headers=headers,
        ).status_code
        == 400
    )

    # Pause R2 (active total drops to 6000) -> activate R3 (active total 7000) ->
    # trying to resume R2 (7000 + 4000 = 11000) must be rejected (400).
    assert client.post(f"/api/v1/split-rules/{r2['id']}/pause", headers=headers).status_code == 200
    assert client.post(f"/api/v1/split-rules/{r3['id']}/activate", headers=headers).status_code == 200
    assert client.post(f"/api/v1/split-rules/{r2['id']}/resume", headers=headers).status_code == 400

    # Lower paused R2 to 3000 -> resume now succeeds (6000 + 1000 + 3000 = 10000).
    assert (
        client.patch(
            f"/api/v1/split-rules/{r2['id']}",
            json={"percentage_bps": 3000},
            headers=headers,
        ).status_code
        == 200
    )
    assert client.post(f"/api/v1/split-rules/{r2['id']}/resume", headers=headers).status_code == 200

    # Filter by status works and orders by priority ASC.
    active_list = client.get("/api/v1/split-rules?status=active", headers=headers).json()
    assert [r["name"] for r in active_list] == ["R1", "R2", "R3"]
    assert client.get("/api/v1/split-rules?status=paused", headers=headers).json() == []


# ---------------------------------------------------------------------------
# Cross-user isolation (404, never 403) & audit logs
# ---------------------------------------------------------------------------


def test_cross_user_isolation_returns_404_and_audit_logs_recorded(
    client: TestClient, db: Session
) -> None:
    user_a, headers_a = _create_user_and_headers(
        db, email="user-a@example.com", kyc_approved=True
    )
    _, headers_b = _create_user_and_headers(
        db, email="user-b@example.com", kyc_approved=True
    )

    wallet_a = client.post(
        "/api/v1/wallets",
        json={"name": "A Wallet", "category": "savings"},
        headers=headers_a,
    ).json()
    benef_a = client.post(
        "/api/v1/beneficiaries",
        json={
            "name": "A Benef",
            "category": "family",
            "bank_name": "UBA",
            "bank_code": "033",
            "account_number": "9988776655",
        },
        headers=headers_a,
    ).json()
    rule_a = client.post(
        "/api/v1/split-rules",
        json={
            "name": "A Rule",
            "wallet_id": wallet_a["id"],
            "method": "fixed",
            "fixed_amount_minor": 25_000,
            "priority": 1,
        },
        headers=headers_a,
    ).json()

    # User B gets 404 (never 403) on all of User A's resources.
    assert client.get(f"/api/v1/wallets/{wallet_a['id']}", headers=headers_b).status_code == 404
    assert client.patch(f"/api/v1/wallets/{wallet_a['id']}", json={"name": "Hijack"}, headers=headers_b).status_code == 404
    assert client.delete(f"/api/v1/wallets/{wallet_a['id']}", headers=headers_b).status_code == 404

    assert client.get(f"/api/v1/beneficiaries/{benef_a['id']}", headers=headers_b).status_code == 404
    assert client.patch(f"/api/v1/beneficiaries/{benef_a['id']}", json={"name": "Hijack"}, headers=headers_b).status_code == 404
    assert client.delete(f"/api/v1/beneficiaries/{benef_a['id']}", headers=headers_b).status_code == 404

    assert client.get(f"/api/v1/split-rules/{rule_a['id']}", headers=headers_b).status_code == 404
    assert client.patch(f"/api/v1/split-rules/{rule_a['id']}", json={"name": "Hijack"}, headers=headers_b).status_code == 404
    assert client.post(f"/api/v1/split-rules/{rule_a['id']}/activate", headers=headers_b).status_code == 404
    assert client.post(f"/api/v1/split-rules/{rule_a['id']}/pause", headers=headers_b).status_code == 404
    assert client.post(f"/api/v1/split-rules/{rule_a['id']}/resume", headers=headers_b).status_code == 404
    assert client.delete(f"/api/v1/split-rules/{rule_a['id']}", headers=headers_b).status_code == 404

    # User B cannot create a rule pointing to User A's wallet or beneficiary (404).
    assert (
        client.post(
            "/api/v1/split-rules",
            json={
                "name": "Cross-user attach",
                "wallet_id": wallet_a["id"],
                "method": "fixed",
                "fixed_amount_minor": 10_000,
                "priority": 1,
            },
            headers=headers_b,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/split-rules",
            json={
                "name": "Cross-user benef attach",
                "beneficiary_id": benef_a["id"],
                "method": "fixed",
                "fixed_amount_minor": 10_000,
                "priority": 1,
            },
            headers=headers_b,
        ).status_code
        == 404
    )

    # Verify audit logs were written for User A's mutations (and never contain raw account number).
    actions = set(
        db.scalars(
            select(AuditLog.action).where(AuditLog.actor_id == user_a.id)
        ).all()
    )
    assert {"wallet.create", "beneficiary.create", "split_rule.create"}.issubset(actions)

    benef_audit = db.scalar(
        select(AuditLog).where(
            AuditLog.actor_id == user_a.id,
            AuditLog.action == "beneficiary.create",
        )
    )
    assert benef_audit is not None
    assert "9988776655" not in str(benef_audit.details)


def test_duplicate_beneficiary_bank_account_rejected_and_recreatable_after_delete(
    client: TestClient, db: Session
) -> None:
    _, headers_a = _create_user_and_headers(db, email="dup-benef-a@example.com")
    _, headers_b = _create_user_and_headers(db, email="dup-benef-b@example.com")

    payload = {
        "name": "Mum",
        "category": "family",
        "bank_name": "GTBank",
        "bank_code": "058",
        "account_number": "1122334455",
    }
    first = client.post("/api/v1/beneficiaries", json=payload, headers=headers_a)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]

    # Same user + same bank_code + same account_number -> 409 Conflict.
    dup = client.post(
        "/api/v1/beneficiaries",
        json={**payload, "name": "Mum Second Label"},
        headers=headers_a,
    )
    assert dup.status_code == 409

    # Another user CAN add the same bank_code + account_number.
    other_user = client.post("/api/v1/beneficiaries", json=payload, headers=headers_b)
    assert other_user.status_code == 201

    # Soft-deleting User A's beneficiary allows User A to re-create it.
    assert client.delete(f"/api/v1/beneficiaries/{first_id}", headers=headers_a).status_code == 204
    recreated = client.post("/api/v1/beneficiaries", json=payload, headers=headers_a)
    assert recreated.status_code == 201
