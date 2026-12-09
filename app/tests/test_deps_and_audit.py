import uuid
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import deps
from app.api.deps import AdminUser, CurrentUser, KycApprovedUser, VerifiedEmailUser
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.models.audit_log import AuditActorType, AuditLog
from app.models.user import KycStatus, User, UserRole
from app.services.audit import log_audit, log_security_event
from app.tests.conftest import override_get_db


def _create_user(
    db: Session,
    *,
    email: str | None = None,
    role: UserRole = UserRole.CUSTOMER,
    is_active: bool = True,
    email_verified: bool = False,
    kyc_approved: bool = False,
) -> User:
    user = User(
        email=email or f"user-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ada",
        last_name="Lovelace",
        role=role.value,
        is_active=is_active,
        email_verified_at=datetime.now(UTC) if email_verified else None,
        kyc_status=KycStatus.APPROVED.value if kyc_approved else KycStatus.NOT_STARTED.value,
        kyc_tier=1 if kyc_approved else 0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _build_guard_client() -> TestClient:
    guard_app = FastAPI()

    @guard_app.get("/me")
    def me(user: CurrentUser) -> dict[str, str]:
        return {"id": str(user.id)}

    @guard_app.get("/onboarding")
    def onboarding(user: VerifiedEmailUser) -> dict[str, str]:
        return {"id": str(user.id)}

    @guard_app.post("/financial-action")
    def financial_action(user: KycApprovedUser) -> dict[str, str]:
        return {"id": str(user.id)}

    @guard_app.get("/admin/overview")
    def admin_overview(user: AdminUser) -> dict[str, str]:
        return {"id": str(user.id)}

    guard_app.dependency_overrides[get_db] = override_get_db
    return TestClient(guard_app)


def test_health_check(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "connected"}


def test_log_audit_persists_and_scrubs_secrets(db: Session) -> None:
    user = _create_user(db)
    ref_id = uuid.uuid4()

    log_audit(
        db,
        actor_type=AuditActorType.CUSTOMER,
        actor_id=user.id,
        action="kyc.submitted",
        entity_type="user",
        entity_id=user.id,
        ip_address="192.0.2.10",
        details={
            "bvn": "22222222222",
            "code": "482910",
            "bank_code": "058",
            "account_number": "0123456789",
            "account_number_masked": "******6789",
            "token_type": "email_verification",
            "access_token": "raw-jwt",
            "nested": ({"password": "secret"},),
            "ref_id": ref_id,
        },
    )
    db.commit()

    saved = db.scalar(select(AuditLog).where(AuditLog.action == "kyc.submitted"))
    assert saved is not None
    assert saved.actor_id == user.id
    assert saved.details == {
        "bvn": "[redacted]",
        "code": "[redacted]",
        "bank_code": "058",
        "account_number": "[redacted]",
        "account_number_masked": "******6789",
        "token_type": "email_verification",
        "access_token": "[redacted]",
        "nested": [{"password": "[redacted]"}],
        "ref_id": str(ref_id),
    }


def test_log_security_event_survives_caller_rollback(db: Session) -> None:
    with pytest.raises(ValueError):
        log_security_event(actor_type="invalid_actor", action="auth.login_failed")

    log_security_event(
        actor_type=AuditActorType.ANONYMOUS,
        action="auth.login_failed",
        ip_address="198.51.100.7",
    )
    db.rollback()

    saved = db.scalar(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
    assert saved is not None
    assert saved.ip_address == "198.51.100.7"


def test_missing_or_invalid_bearer_token_returns_401(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard_client = _build_guard_client()

    assert guard_client.get("/me").status_code == 401
    assert (
        guard_client.get(
            "/me", headers={"Authorization": "Bearer not-a-jwt"}
        ).status_code
        == 401
    )

    monkeypatch.setattr(
        deps, "decode_access_token", lambda _tok: {"sub": 12345, "type": "access"}
    )
    assert (
        guard_client.get(
            "/me", headers={"Authorization": "Bearer fake-token"}
        ).status_code
        == 401
    )


def test_inactive_user_returns_401(db: Session) -> None:
    user = _create_user(db, is_active=False)
    guard_client = _build_guard_client()
    token = create_access_token(user.id, user.role)

    resp = guard_client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_email_and_kyc_gates_enforced(db: Session) -> None:
    unverified_user = _create_user(db, email_verified=False, kyc_approved=False)
    email_only_user = _create_user(db, email_verified=True, kyc_approved=False)
    fully_verified_user = _create_user(db, email_verified=True, kyc_approved=True)
    guard_client = _build_guard_client()

    unverified_headers = {
        "Authorization": f"Bearer {create_access_token(unverified_user.id, unverified_user.role)}"
    }
    assert guard_client.get("/me", headers=unverified_headers).status_code == 200
    assert guard_client.get("/onboarding", headers=unverified_headers).status_code == 403
    assert (
        guard_client.post("/financial-action", headers=unverified_headers).status_code
        == 403
    )

    email_only_headers = {
        "Authorization": f"Bearer {create_access_token(email_only_user.id, email_only_user.role)}"
    }
    assert guard_client.get("/onboarding", headers=email_only_headers).status_code == 200
    assert (
        guard_client.post("/financial-action", headers=email_only_headers).status_code
        == 403
    )

    kyc_headers = {
        "Authorization": f"Bearer {create_access_token(fully_verified_user.id, fully_verified_user.role)}"
    }
    assert (
        guard_client.post("/financial-action", headers=kyc_headers).status_code == 200
    )


def test_require_admin_blocks_customer_and_persists_audit_row(db: Session) -> None:
    customer = _create_user(db, role=UserRole.CUSTOMER, email_verified=True)
    admin = _create_user(db, role=UserRole.ADMIN, email_verified=True)
    guard_client = _build_guard_client()

    customer_headers = {
        "Authorization": f"Bearer {create_access_token(customer.id, customer.role)}"
    }
    resp = guard_client.get("/admin/overview", headers=customer_headers)
    assert resp.status_code == 403

    saved = db.scalar(
        select(AuditLog).where(AuditLog.action == "admin.access_denied")
    )
    assert saved is not None
    assert saved.actor_id == customer.id
    assert saved.actor_type == "customer"
    assert saved.ip_address == "testclient"

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin.id, admin.role)}"
    }
    assert guard_client.get("/admin/overview", headers=admin_headers).status_code == 200
