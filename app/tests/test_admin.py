from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.payments_paystack import PaystackPaymentProvider
from app.core.security import create_access_token, hash_password
from app.models.admin_payin_run import AdminPayInRun, AdminPayInRunStatus
from app.models.audit_log import AuditActorType, AuditLog
from app.models.outbound_transfer import OutboundTransfer, OutboundTransferStatus
from app.models.salary_inflow import SalaryInflow
from app.models.split_execution import SplitExecution
from app.models.user import KycStatus, User, UserRole
from app.ports.payments import (
    NormalizedTransferResult,
    PaymentProviderError,
    TransferStatus,
)
from app.tests.fakes import FakePaymentProvider


def _create_user(
    db: Session,
    *,
    email: str,
    role: UserRole = UserRole.CUSTOMER,
    kyc_approved: bool = True,
    email_verified: bool = True,
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ada" if role == UserRole.CUSTOMER else "Super",
        last_name="Lovelace" if role == UserRole.CUSTOMER else "Admin",
        role=role.value,
        email_verified_at=datetime.now(UTC) if email_verified else None,
        country="NG",
        phone_number="+2348012345678",
        kyc_status=KycStatus.APPROVED.value if kyc_approved else KycStatus.NOT_STARTED.value,
        kyc_tier=1 if kyc_approved else 0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user_id=user.id, role=user.role)
    return user, {"Authorization": f"Bearer {token}"}


def test_admin_rbac_and_auth_guards(client: TestClient, db: Session) -> None:
    customer, customer_headers = _create_user(
        db, email="cust-rbac@example.com", role=UserRole.CUSTOMER
    )
    admin, _ = _create_user(
        db, email="admin-rbac@example.com", role=UserRole.ADMIN
    )

    # Customer credentials rejected on admin login
    resp = client.post(
        "/api/v1/admin/auth/login",
        json={"email": customer.email, "password": "StrongPass123!"},
    )
    assert resp.status_code == 403

    # Customer JWT rejected on admin routes
    for method, path in [
        ("GET", "/api/v1/admin/me"),
        ("GET", "/api/v1/admin/overview"),
        ("GET", "/api/v1/admin/users"),
        ("GET", "/api/v1/admin/salary-transactions"),
        ("GET", "/api/v1/admin/pay-ins"),
        ("GET", "/api/v1/admin/reconciliation"),
    ]:
        r = client.request(method, path, headers=customer_headers)
        assert r.status_code == 403, f"Expected 403 for {method} {path}, got {r.status_code}"

    # Admin login succeeds, returns tokens, and logs audit
    login_resp = client.post(
        "/api/v1/admin/auth/login",
        json={"email": admin.email, "password": "StrongPass123!"},
    )
    assert login_resp.status_code == 200
    assert login_resp.headers.get("cache-control") == "no-store"
    admin_token = login_resp.json()["access_token"]
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    me_resp = client.get("/api/v1/admin/me", headers=admin_headers)
    assert me_resp.status_code == 200
    assert me_resp.json()["role"] == UserRole.ADMIN.value

    patch_resp = client.patch(
        "/api/v1/admin/me",
        headers=admin_headers,
        json={"first_name": "Ops", "last_name": "Lead"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["first_name"] == "Ops"

    audit_actions = list(
        db.scalars(
            select(AuditLog.action).where(
                AuditLog.actor_id == admin.id,
                AuditLog.actor_type == AuditActorType.ADMIN.value,
            )
        ).all()
    )
    assert "admin.login" in audit_actions
    assert "admin.profile_updated" in audit_actions


def test_admin_overview_customer_only_and_user_masking(
    client: TestClient, db: Session
) -> None:
    _, admin_headers = _create_user(
        db, email="admin-vis@example.com", role=UserRole.ADMIN
    )
    verified_cust, cust_headers = _create_user(
        db, email="verified-cust@example.com", kyc_approved=True
    )
    _create_user(
        db, email="unverified-cust@example.com", kyc_approved=False
    )

    # Provision salary account + create beneficiary with raw 10-digit account number
    prov = client.post("/api/v1/salary-account/provision", headers=cust_headers)
    assert prov.status_code == 200
    raw_salary_acct = prov.json()["account_number"]

    ben = client.post(
        "/api/v1/beneficiaries",
        headers=cust_headers,
        json={
            "name": "Mum",
            "category": "family",
            "bank_name": "GTBank",
            "bank_code": "058",
            "account_number": "0123456789",
            "account_name": "Jane Doe",
        },
    )
    assert ben.status_code == 201

    # Overview counts only customer role (excludes admin)
    ov = client.get("/api/v1/admin/overview", headers=admin_headers)
    assert ov.status_code == 200
    data = ov.json()
    assert data["total_users"] == 2
    assert data["verified_users"] == 1
    assert data["unverified_users"] == 1
    assert data["total_confirmed_salary_minor"] == 0

    # User detail masks email, salary account number, and beneficiary account number
    detail = client.get(
        f"/api/v1/admin/users/{verified_cust.id}", headers=admin_headers
    )
    assert detail.status_code == 200
    body = detail.json()
    assert body["user"]["payin_eligible"] is True
    assert body["user"]["email_masked"] != verified_cust.email
    assert body["salary_account"]["account_number_masked"] != raw_salary_acct
    assert body["salary_account"]["account_number_masked"].endswith(raw_salary_acct[-4:])
    assert body["beneficiaries"][0]["account_number_masked"] == "******6789"
    assert "0123456789" not in detail.text


def test_admin_test_payin_pipeline_idempotency_and_eligibility(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    admin, admin_headers = _create_user(
        db, email="admin-payin@example.com", role=UserRole.ADMIN
    )
    unverified, _ = _create_user(
        db, email="unverified-payin@example.com", kyc_approved=False
    )
    verified, cust_headers = _create_user(
        db, email="verified-payin@example.com", kyc_approved=True
    )

    # Unverified user rejected
    r_unv = client.post(
        "/api/v1/admin/pay-ins",
        headers=admin_headers,
        json={"user_id": str(unverified.id), "amount_minor": 100_000_00},
    )
    assert r_unv.status_code == 400

    # Verified user without salary account rejected
    r_no_acct = client.post(
        "/api/v1/admin/pay-ins",
        headers=admin_headers,
        json={"user_id": str(verified.id), "amount_minor": 100_000_00},
    )
    assert r_no_acct.status_code == 400

    # Provision salary account, wallet, and active 50% rule
    assert client.post("/api/v1/salary-account/provision", headers=cust_headers).status_code == 200
    w = client.post(
        "/api/v1/wallets",
        headers=cust_headers,
        json={"name": "Savings", "category": "savings"},
    )
    assert w.status_code == 201
    wallet_id = w.json()["id"]

    rule = client.post(
        "/api/v1/split-rules",
        headers=cust_headers,
        json={
            "name": "Half to Savings",
            "wallet_id": wallet_id,
            "method": "percentage",
            "percentage_bps": 5000,
            "priority": 1,
        },
    )
    assert rule.status_code == 201
    assert (
        client.post(
            f"/api/v1/split-rules/{rule.json()['id']}/activate", headers=cust_headers
        ).status_code
        == 200
    )

    # Trigger admin test pay-in with Idempotency-Key
    idem_headers = {**admin_headers, "Idempotency-Key": "adm-idem-001"}
    payin_resp = client.post(
        "/api/v1/admin/pay-ins",
        headers=idem_headers,
        json={"user_id": str(verified.id), "amount_minor": 200_000_00},
    )
    assert payin_resp.status_code == 201
    run_data = payin_resp.json()
    assert run_data["status"] == AdminPayInRunStatus.COMPLETED.value
    assert run_data["salary_inflow_id"] is not None
    assert run_data["split_execution_id"] is not None
    assert run_data["split_execution"]["total_wallet_allocated_minor"] == 100_000_00
    assert run_data["split_execution"]["remaining_amount_minor"] == 100_000_00

    # Verify SalaryInflow has trusted is_admin_test=True
    inflow = db.get(SalaryInflow, run_data["salary_inflow_id"])
    assert inflow is not None
    assert inflow.is_admin_test is True

    # Replay with same Idempotency-Key returns same run without double-crediting
    replay_resp = client.post(
        "/api/v1/admin/pay-ins",
        headers=idem_headers,
        json={"user_id": str(verified.id), "amount_minor": 200_000_00},
    )
    assert replay_resp.status_code == 201
    assert replay_resp.json()["id"] == run_data["id"]

    inflow_count = len(
        db.scalars(
            select(SalaryInflow).where(SalaryInflow.user_id == verified.id)
        ).all()
    )
    assert inflow_count == 1

    # Live-key guard on PaystackPaymentProvider.build_test_payin_webhook
    live_provider = PaystackPaymentProvider(
        secret_key="sk_live_should_never_simulate",
        webhook_secret="sk_live_should_never_simulate",
    )
    try:
        live_provider.build_test_payin_webhook(
            account_number="9000000001",
            amount_minor=10_000_00,
            currency="NGN",
            reference="ref-live",
            customer_email="a@b.com",
        )
        assert False, "Expected PaymentProviderError for sk_live_ key"
    except PaymentProviderError as exc:
        assert exc.status_code == 403

    # Audit log recorded for admin test pay-in
    audit = db.scalar(
        select(AuditLog).where(
            AuditLog.actor_id == admin.id,
            AuditLog.action == "admin.test_payin_triggered",
        )
    )
    assert audit is not None


def test_admin_reconciliation_view_and_run(
    client: TestClient,
    db: Session,
    fake_payments: FakePaymentProvider,
) -> None:
    admin, admin_headers = _create_user(
        db, email="admin-recon@example.com", role=UserRole.ADMIN
    )
    verified, cust_headers = _create_user(
        db, email="cust-recon@example.com", kyc_approved=True
    )

    assert client.post("/api/v1/salary-account/provision", headers=cust_headers).status_code == 200
    ben = client.post(
        "/api/v1/beneficiaries",
        headers=cust_headers,
        json={
            "name": "Landlord",
            "category": "rent",
            "bank_name": "GTBank",
            "bank_code": "058",
            "account_number": "0987654321",
            "account_name": "Landlord Name",
        },
    )
    assert ben.status_code == 201
    ben_id = ben.json()["id"]

    rule = client.post(
        "/api/v1/split-rules",
        headers=cust_headers,
        json={
            "name": "Rent",
            "beneficiary_id": ben_id,
            "method": "fixed",
            "fixed_amount_minor": 50_000_00,
            "priority": 1,
        },
    )
    assert rule.status_code == 201
    assert (
        client.post(
            f"/api/v1/split-rules/{rule.json()['id']}/activate", headers=cust_headers
        ).status_code
        == 200
    )

    # Trigger admin test pay-in -> dispatches pending outbound transfer
    fake_payments.default_initiate_status = TransferStatus.PENDING
    payin = client.post(
        "/api/v1/admin/pay-ins",
        headers=admin_headers,
        json={"user_id": str(verified.id), "amount_minor": 100_000_00},
    )
    assert payin.status_code == 201

    # Make transfer stale so reconcile_pending_transfers picks it up
    transfer = db.scalar(
        select(OutboundTransfer).where(OutboundTransfer.user_id == verified.id)
    )
    assert transfer is not None
    assert transfer.status == OutboundTransferStatus.PENDING.value
    transfer.updated_at = datetime.now(UTC) - timedelta(hours=1)
    db.commit()

    # GET /admin/reconciliation surfaces the pending transfer with masked account
    recon_get = client.get("/api/v1/admin/reconciliation", headers=admin_headers)
    assert recon_get.status_code == 200
    assert recon_get.json()["pending_count"] == 1
    assert recon_get.json()["items"][0]["beneficiary_account_masked"] == "******4321"
    assert "0987654321" not in recon_get.text

    # Provider now reports SUCCESS; POST /admin/reconciliation/run settles it
    fake_payments.transfers[transfer.idempotency_key] = NormalizedTransferResult(
        provider="paystack",
        idempotency_key=transfer.idempotency_key,
        status=TransferStatus.SUCCESS,
        provider_transfer_code="TRF_settled_1",
        provider_reference=transfer.idempotency_key,
        amount_minor=transfer.amount_minor,
        currency=transfer.currency,
    )
    recon_run = client.post("/api/v1/admin/reconciliation/run", headers=admin_headers)
    assert recon_run.status_code == 200
    assert recon_run.json()["settled"] == 1

    db.refresh(transfer)
    assert transfer.status == OutboundTransferStatus.SUCCESS.value

    audit = db.scalar(
        select(AuditLog).where(
            AuditLog.actor_id == admin.id,
            AuditLog.action == "admin.reconciliation_run",
        )
    )
    assert audit is not None
