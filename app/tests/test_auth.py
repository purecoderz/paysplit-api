import re

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.scripts.seed_admin import seed_admin_user
from app.tests.fakes import InMemoryEmailProvider


def _extract_otp_code(text_body: str | None) -> str:
    assert text_body is not None
    match = re.search(r"code is:\s*(\d{6})", text_body, re.IGNORECASE)
    assert match is not None, f"No 6-digit OTP found in email text: {text_body}"
    return match.group(1)


def _register(
    client: TestClient,
    *,
    email: str = "ada@example.com",
    password: str = "StrongPass123!",
) -> dict:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ada",
            "last_name": "Lovelace",
            "email": email,
            "password": password,
            "confirm_password": password,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_register_verify_email_otp_and_resend_cooldown(
    client: TestClient, email_box: InMemoryEmailProvider
) -> None:
    reg_body = _register(client, email="  Ada@Example.COM ")
    assert reg_body["user"]["email"] == "ada@example.com"
    assert reg_body["user"]["is_email_verified"] is False
    assert len(email_box.sent) == 1

    dup_resp = client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ada",
            "last_name": "Lovelace",
            "email": "ada@example.com",
            "password": "StrongPass123!",
            "confirm_password": "StrongPass123!",
        },
    )
    assert dup_resp.status_code == 409

    cooldown_resp = client.post(
        "/api/v1/auth/resend-verification",
        json={"email": "ada@example.com"},
    )
    # Cooldown is silent (200, no email) so it can't be told apart from an unknown email.
    assert cooldown_resp.status_code == 200
    assert len(email_box.sent) == 1

    unknown_resend = client.post(
        "/api/v1/auth/resend-verification",
        json={"email": "nobody@example.com"},
    )
    assert unknown_resend.status_code == 200
    assert len(email_box.sent) == 1

    otp_code = _extract_otp_code(email_box.sent[0].text)
    verify_resp = client.post(
        "/api/v1/auth/verify-email",
        json={"email": "ada@example.com", "code": otp_code},
    )
    assert verify_resp.status_code == 200
    assert verify_resp.json()["user"]["is_email_verified"] is True

    replay_resp = client.post(
        "/api/v1/auth/verify-email",
        json={"email": "ada@example.com", "code": otp_code},
    )
    assert replay_resp.status_code == 400


def test_otp_code_burns_after_five_wrong_attempts(
    client: TestClient, email_box: InMemoryEmailProvider, db: Session
) -> None:
    _register(client, email="lockout@example.com")
    real_code = _extract_otp_code(email_box.sent[-1].text)
    wrong_code = "000000" if real_code != "000000" else "999999"

    for _ in range(5):
        resp = client.post(
            "/api/v1/auth/verify-email",
            json={"email": "lockout@example.com", "code": wrong_code},
        )
        assert resp.status_code == 400

    burned_log = db.scalar(
        select(AuditLog).where(AuditLog.action == "auth.otp_burned")
    )
    assert burned_log is not None
    assert burned_log.details == {"token_type": "email_verification"}

    burned_resp = client.post(
        "/api/v1/auth/verify-email",
        json={"email": "lockout@example.com", "code": real_code},
    )
    assert burned_resp.status_code == 400


def test_login_me_refresh_rotation_and_logout(
    client: TestClient, db: Session, email_box: InMemoryEmailProvider
) -> None:
    _register(client, email="grace@example.com")

    unverified_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "grace@example.com", "password": "StrongPass123!"},
    )
    assert unverified_resp.status_code == 403

    verify_code = _extract_otp_code(email_box.sent[0].text)
    verify_resp = client.post(
        "/api/v1/auth/verify-email",
        json={"email": "grace@example.com", "code": verify_code},
    )
    assert verify_resp.status_code == 200

    bad_pw_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "grace@example.com", "password": "WrongPassword1"},
    )
    assert bad_pw_resp.status_code == 401

    unknown_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "ghost@example.com", "password": "WrongPassword1"},
    )
    assert unknown_resp.status_code == 401

    failed_logs = db.scalars(
        select(AuditLog).where(AuditLog.action == "auth.login_failed")
    ).all()
    assert len(failed_logs) == 3

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "grace@example.com", "password": "StrongPass123!"},
    )
    assert login_resp.status_code == 200
    assert login_resp.headers["Cache-Control"] == "no-store"
    assert login_resp.headers["X-Content-Type-Options"] == "nosniff"
    assert login_resp.headers["X-Frame-Options"] == "DENY"
    tokens = login_resp.json()
    access_1 = tokens["access_token"]
    refresh_1 = tokens["refresh_token"]

    me_resp = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {access_1}"},
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "grace@example.com"

    refresh_resp = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": refresh_1},
    )
    assert refresh_resp.status_code == 200
    refresh_2 = refresh_resp.json()["refresh_token"]
    assert refresh_2 != refresh_1

    logout_resp = client.post(
        "/api/v1/auth/logout",
        json={"refresh_token": refresh_2},
    )
    assert logout_resp.status_code == 200

    after_logout = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": refresh_2},
    )
    assert after_logout.status_code == 401


def test_forgot_and_reset_password_otp_revokes_active_sessions(
    client: TestClient, email_box: InMemoryEmailProvider
) -> None:
    _register(client, email="turing@example.com")
    verify_code = _extract_otp_code(email_box.sent[0].text)
    assert (
        client.post(
            "/api/v1/auth/verify-email",
            json={"email": "turing@example.com", "code": verify_code},
        ).status_code
        == 200
    )
    email_box.sent.clear()

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "turing@example.com", "password": "StrongPass123!"},
    )
    old_refresh = login_resp.json()["refresh_token"]

    forgot_resp = client.post(
        "/api/v1/auth/forgot-password",
        json={"email": "turing@example.com"},
    )
    assert forgot_resp.status_code == 200
    assert len(email_box.sent) == 1

    reset_code = _extract_otp_code(email_box.sent[0].text)
    reset_resp = client.post(
        "/api/v1/auth/reset-password",
        json={
            "email": "turing@example.com",
            "code": reset_code,
            "password": "NewStrongerPass456!",
            "confirm_password": "NewStrongerPass456!",
        },
    )
    assert reset_resp.status_code == 200

    revoked_check = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": old_refresh},
    )
    assert revoked_check.status_code == 401

    old_login = client.post(
        "/api/v1/auth/login",
        json={"email": "turing@example.com", "password": "StrongPass123!"},
    )
    assert old_login.status_code == 401

    new_login = client.post(
        "/api/v1/auth/login",
        json={"email": "turing@example.com", "password": "NewStrongerPass456!"},
    )
    assert new_login.status_code == 200


def test_auth_endpoints_enforce_ip_rate_limits(client: TestClient) -> None:
    for i in range(5):
        resp = client.post(
            "/api/v1/auth/forgot-password",
            json={"email": f"user{i}@example.com"},
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/api/v1/auth/forgot-password",
        json={"email": "user6@example.com"},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_seed_admin_script_is_idempotent_and_logs_in(
    client: TestClient, db: Session
) -> None:
    admin, created = seed_admin_user(
        db,
        email="  Admin@Example.COM ",
        password="AdminStrongPass123!",
        first_name="System",
        last_name="Admin",
    )
    assert created is True
    assert admin.email == "admin@example.com"
    assert admin.is_admin is True
    assert admin.is_email_verified is True

    admin_again, changed_again = seed_admin_user(
        db,
        email="admin@example.com",
        password="AdminStrongPass123!",
    )
    assert changed_again is False
    assert admin_again.id == admin.id

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@example.com", "password": "AdminStrongPass123!"},
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["user"]["role"] == "admin"


def test_multi_device_logout_and_stolen_refresh_reuse_lockdown(
    client: TestClient, db: Session, email_box: InMemoryEmailProvider
) -> None:
    _register(client, email="multi@example.com")
    verify_code = _extract_otp_code(email_box.sent[0].text)
    assert (
        client.post(
            "/api/v1/auth/verify-email",
            json={"email": "multi@example.com", "code": verify_code},
        ).status_code
        == 200
    )

    phone_login = client.post(
        "/api/v1/auth/login",
        json={"email": "multi@example.com", "password": "StrongPass123!"},
    )
    laptop_login = client.post(
        "/api/v1/auth/login",
        json={"email": "multi@example.com", "password": "StrongPass123!"},
    )
    r_phone_1 = phone_login.json()["refresh_token"]
    r_laptop_1 = laptop_login.json()["refresh_token"]

    assert (
        client.post("/api/v1/auth/logout", json={"refresh_token": r_laptop_1}).status_code
        == 200
    )
    assert (
        client.post("/api/v1/auth/refresh", json={"refresh_token": r_laptop_1}).status_code
        == 401
    )

    thief_refresh = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": r_phone_1}
    )
    assert thief_refresh.status_code == 200
    r_thief_2 = thief_refresh.json()["refresh_token"]

    victim_replay = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": r_phone_1}
    )
    assert victim_replay.status_code == 401

    reuse_audit = db.scalar(
        select(AuditLog).where(
            AuditLog.action == "auth.refresh_token_reuse_detected"
        )
    )
    assert reuse_audit is not None

    thief_blocked = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": r_thief_2}
    )
    assert thief_blocked.status_code == 401
