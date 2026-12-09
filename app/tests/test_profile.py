from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.limits import get_tier_limits
from app.core.security import create_access_token, hash_password
from app.models.audit_log import AuditLog
from app.models.user import KycStatus, User
from app.schemas.user import normalize_and_validate_phone
from app.services.user import compute_next_expected_salary_date


def _seed_user(
    db: Session,
    *,
    email_verified: bool = True,
    kyc_approved: bool = False,
) -> tuple[User, dict[str, str]]:
    user = User(
        email="profile-user@example.com",
        hashed_password=hash_password("StrongPass123!"),
        first_name="Chidi",
        last_name="Okafor",
        email_verified_at=datetime.now(UTC) if email_verified else None,
        kyc_status=(
            KycStatus.APPROVED.value if kyc_approved else KycStatus.NOT_STARTED.value
        ),
        kyc_tier=1 if kyc_approved else 0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user.id, user.role)
    return user, {"Authorization": f"Bearer {token}"}


def test_tier_limits_constants() -> None:
    t0 = get_tier_limits(0)
    assert t0.can_disburse is False
    assert t0.max_single_transfer_minor == 0

    t1 = get_tier_limits(1)
    assert t1.can_disburse is True
    assert t1.max_single_transfer_minor == 50_000_000

    t_high = get_tier_limits(99)
    assert t_high.tier == 2


def test_phone_normalization_by_country() -> None:
    assert normalize_and_validate_phone("NG", "0801 234-5678") == "+2348012345678"
    assert normalize_and_validate_phone("NG", "2349012345678") == "+2349012345678"
    assert normalize_and_validate_phone("GB", "07911123456") == "+447911123456"
    assert normalize_and_validate_phone("US", "4155552671") == "+14155552671"

    with pytest.raises(ValueError):
        normalize_and_validate_phone("NG", "01234567890")

    with pytest.raises(ValueError):
        normalize_and_validate_phone("US", "08012345678")


def test_expected_salary_date_clamps_short_months_and_rolls_over() -> None:
    assert compute_next_expected_salary_date(
        31,
        tz_name="Africa/Lagos",
        reference_now=datetime(2027, 2, 10, 12, 0, tzinfo=UTC),
    ) == date(2027, 2, 28)

    assert compute_next_expected_salary_date(
        31,
        tz_name="Africa/Lagos",
        reference_now=datetime(2028, 2, 10, 12, 0, tzinfo=UTC),
    ) == date(2028, 2, 29)

    assert compute_next_expected_salary_date(
        25,
        tz_name="Africa/Lagos",
        reference_now=datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
    ) == date(2027, 1, 25)

    assert compute_next_expected_salary_date(
        31,
        tz_name="Africa/Lagos",
        reference_now=datetime(2027, 4, 1, 12, 0, tzinfo=UTC),
    ) == date(2027, 4, 30)


def test_unverified_email_blocked_from_profile_setup(
    client: TestClient, db: Session
) -> None:
    _, headers = _seed_user(db, email_verified=False)

    assert client.get("/api/v1/users/me", headers=headers).status_code == 403
    resp = client.put(
        "/api/v1/users/me/profile",
        headers=headers,
        json={"country": "NG", "phone_number": "08012345678"},
    )
    assert resp.status_code == 403


def test_profile_setup_salary_day_and_onboarding_progression(
    client: TestClient, db: Session
) -> None:
    user, headers = _seed_user(db, email_verified=True)

    initial = client.get("/api/v1/users/me", headers=headers)
    assert initial.status_code == 200
    assert initial.json()["is_profile_complete"] is False
    assert initial.json()["next_onboarding_step"] == "complete_profile"
    assert initial.json()["limits"]["can_disburse"] is False

    bad_country = client.put(
        "/api/v1/users/me/profile",
        headers=headers,
        json={"country": "GH", "phone_number": "+233241234567"},
    )
    assert bad_country.status_code == 422
    assert "not supported yet" in bad_country.text

    bad_phone = client.put(
        "/api/v1/users/me/profile",
        headers=headers,
        json={"country": "NG", "phone_number": "12345"},
    )
    assert bad_phone.status_code == 422

    setup_resp = client.put(
        "/api/v1/users/me/profile",
        headers=headers,
        json={"country": "ng", "phone_number": "08012345678"},
    )
    assert setup_resp.status_code == 200
    body = setup_resp.json()
    assert body["country"] == "NG"
    assert body["currency"] == "NGN"
    assert body["phone_number"] == "+2348012345678"
    assert body["is_profile_complete"] is True
    assert body["next_onboarding_step"] == "complete_kyc"

    salary_resp = client.put(
        "/api/v1/users/me/salary-day",
        headers=headers,
        json={"expected_salary_day": 28},
    )
    assert salary_resp.status_code == 200
    assert salary_resp.json()["expected_salary_day"] == 28
    assert salary_resp.json()["next_expected_salary_date"] is not None

    audit_actions = set(
        db.scalars(select(AuditLog.action).where(AuditLog.actor_id == user.id)).all()
    )
    assert {"profile.setup_completed", "profile.salary_day_updated"} <= audit_actions


def test_country_change_blocked_once_kyc_has_started(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.schemas import user as user_schemas

    monkeypatch.setattr(
        user_schemas, "SUPPORTED_COUNTRIES", frozenset({"NG", "US"})
    )
    user, headers = _seed_user(db, email_verified=True, kyc_approved=False)
    user.country = "NG"
    user.phone_number = "+2348012345678"
    user.kyc_status = KycStatus.IN_PROGRESS.value
    db.commit()

    resp = client.patch(
        "/api/v1/users/me/profile",
        headers=headers,
        json={"country": "US", "phone_number": "+14155552671"},
    )
    assert resp.status_code == 409
    assert "once KYC has started" in resp.text
