from datetime import UTC, datetime

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import require_kyc_verified
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    hash_identifier,
    hash_password,
    mask_identifier,
)
from app.models.audit_log import AuditActorType, AuditLog
from app.models.kyc_verification import KycIdType, KycStageStatus, KycVerification
from app.models.user import KycStatus, User
from app.services.kyc import apply_kyc_result, derive_overall_kyc_status
from app.tests.conftest import override_get_db
from app.tests.fakes import FakeVerificationProvider, InMemoryEmailProvider

VALID_SELFIE_BYTES = b"\xff\xd8\xff\xe0fake-jpeg-bytes-12345"
SELFIE_FILES = {"selfie": ("selfie.jpg", VALID_SELFIE_BYTES, "image/jpeg")}


def _create_verified_email_user(
    db: Session, *, email: str = "kyc-flow@example.com"
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ngozi",
        last_name="Adeyemi",
        email_verified_at=datetime.now(UTC),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user.id, user.role)
    return user, {"Authorization": f"Bearer {token}"}


def _build_disbursement_probe_client() -> TestClient:
    probe_app = FastAPI()

    @probe_app.post("/disbursement-probe")
    def disburse(user: User = Depends(require_kyc_verified)) -> dict[str, str]:
        return {"user_id": str(user.id), "status": "disbursement_allowed"}

    probe_app.dependency_overrides[get_db] = override_get_db
    return TestClient(probe_app)


def test_derive_overall_kyc_status_transitions() -> None:
    assert (
        derive_overall_kyc_status(
            identity_status=KycStageStatus.NOT_STARTED,
            liveness_status=KycStageStatus.NOT_STARTED,
        )
        == KycStatus.NOT_STARTED
    )
    assert (
        derive_overall_kyc_status(
            identity_status=KycStageStatus.APPROVED,
            liveness_status=KycStageStatus.NOT_STARTED,
        )
        == KycStatus.IN_PROGRESS
    )
    assert (
        derive_overall_kyc_status(
            identity_status=KycStageStatus.APPROVED,
            liveness_status=KycStageStatus.APPROVED,
        )
        == KycStatus.APPROVED
    )
    assert (
        derive_overall_kyc_status(
            identity_status=KycStageStatus.APPROVED,
            liveness_status=KycStageStatus.REJECTED,
        )
        == KycStatus.REJECTED
    )


def test_apply_kyc_result_keeps_user_tier_and_verification_in_lockstep(
    db: Session,
) -> None:
    user = User(
        email="kyc-user@example.com",
        hashed_password=hash_password("StrongPass123!"),
        first_name="Ngozi",
        last_name="Adeyemi",
        country="NG",
        phone_number="+2348012345678",
    )
    db.add(user)
    db.flush()

    verification = KycVerification(
        user_id=user.id,
        provider="dojah",
        country="NG",
        id_type=KycIdType.BVN.value,
        id_number_masked=mask_identifier("22222222222"),
        id_number_hash=hash_identifier(
            country="NG", id_type="bvn", raw_id="22222222222"
        ),
        identity_status=KycStageStatus.APPROVED.value,
        liveness_status=KycStageStatus.NOT_STARTED.value,
        overall_status=KycStatus.NOT_STARTED.value,
    )
    db.add(verification)
    db.flush()

    with pytest.raises(ValueError):
        apply_kyc_result(
            db,
            user=user,
            new_status=KycStatus.APPROVED,
            actor_type=AuditActorType.SYSTEM,
            verification=verification,
        )

    assert apply_kyc_result(
        db,
        user=user,
        new_status=KycStatus.IN_PROGRESS,
        actor_type=AuditActorType.CUSTOMER,
        actor_id=user.id,
        verification=verification,
    )
    db.commit()
    assert user.kyc_status == KycStatus.IN_PROGRESS.value
    assert user.kyc_tier == 0

    verification.liveness_status = KycStageStatus.APPROVED.value
    assert apply_kyc_result(
        db,
        user=user,
        new_status=KycStatus.APPROVED,
        actor_type=AuditActorType.CUSTOMER,
        actor_id=user.id,
        verification=verification,
    )
    db.commit()
    assert user.is_kyc_verified is True
    assert user.kyc_tier == 1

    assert (
        apply_kyc_result(
            db,
            user=user,
            new_status=KycStatus.APPROVED,
            actor_type=AuditActorType.SYSTEM,
        )
        is False
    )

    assert apply_kyc_result(
        db,
        user=user,
        new_status=KycStatus.REVERIFICATION_REQUIRED,
        actor_type=AuditActorType.ADMIN,
        reason="Manual review triggered",
    )
    db.commit()
    db.refresh(verification)
    assert user.kyc_tier == 0
    assert verification.overall_status == KycStatus.REVERIFICATION_REQUIRED.value


def test_end_to_end_kyc_flow_blocks_disbursement_until_both_stages_pass(
    client: TestClient,
    db: Session,
    email_box: InMemoryEmailProvider,
    fake_kyc: FakeVerificationProvider,
) -> None:
    user, headers = _create_verified_email_user(db)
    disbursement_client = _build_disbursement_probe_client()

    # Stage 2 Done-when check #1: unverified user blocked from disbursement via direct API call.
    assert (
        disbursement_client.post("/disbursement-probe", headers=headers).status_code
        == 403
    )

    # Identity submission blocked before profile setup (country + phone).
    assert (
        client.post(
            "/api/v1/kyc/identity",
            headers=headers,
            json={"id_type": "nin", "id_number": "70123456789"},
        ).status_code
        == 400
    )

    assert (
        client.put(
            "/api/v1/users/me/profile",
            headers=headers,
            json={"country": "NG", "phone_number": "08012345678"},
        ).status_code
        == 200
    )

    # Liveness blocked before identity passes.
    assert (
        client.post(
            "/api/v1/kyc/liveness",
            headers=headers,
            files=SELFIE_FILES,
        ).status_code
        == 400
    )

    # Invalid BVN rejected -> user remains tier 0 and blocked from disbursement.
    bad_id_resp = client.post(
        "/api/v1/kyc/identity",
        headers=headers,
        json={"id_type": "bvn", "id_number": "11111111111"},
    )
    assert bad_id_resp.status_code == 200
    assert bad_id_resp.json()["kyc_status"] == "rejected"
    assert bad_id_resp.json()["kyc_tier"] == 0
    assert bad_id_resp.json()["next_step"] == "retry_identity"
    assert len(email_box.sent) == 1
    assert (
        disbursement_client.post("/disbursement-probe", headers=headers).status_code
        == 403
    )

    # Retry with valid sandbox NIN -> identity=approved, overall=in_progress, STILL blocked without liveness!
    good_id_resp = client.post(
        "/api/v1/kyc/identity",
        headers=headers,
        json={"id_type": "nin", "id_number": "70123456789"},
    )
    assert good_id_resp.status_code == 200
    id_body = good_id_resp.json()
    assert id_body["identity_status"] == "approved"
    assert id_body["liveness_status"] == "not_started"
    assert id_body["kyc_status"] == "in_progress"
    assert id_body["kyc_tier"] == 0
    assert id_body["id_number_masked"] == "*******6789"
    assert id_body["next_step"] == "submit_liveness"
    assert (
        disbursement_client.post("/disbursement-probe", headers=headers).status_code
        == 403
    )

    # Failed liveness check -> rejected, identity stays approved so user only retries liveness.
    fake_kyc.fail_next_liveness = True
    failed_live_resp = client.post(
        "/api/v1/kyc/liveness",
        headers=headers,
        files=SELFIE_FILES,
    )
    assert failed_live_resp.status_code == 200
    assert failed_live_resp.json()["identity_status"] == "approved"
    assert failed_live_resp.json()["liveness_status"] == "rejected"
    assert failed_live_resp.json()["kyc_status"] == "rejected"
    assert failed_live_resp.json()["next_step"] == "retry_liveness"
    assert (
        disbursement_client.post("/disbursement-probe", headers=headers).status_code
        == 403
    )

    # Passing liveness -> both stages approved -> kyc_status='approved', kyc_tier=1 -> disbursement unlocked!
    pass_live_resp = client.post(
        "/api/v1/kyc/liveness",
        headers=headers,
        files=SELFIE_FILES,
    )
    assert pass_live_resp.status_code == 200
    final_body = pass_live_resp.json()
    assert final_body["kyc_status"] == "approved"
    assert final_body["kyc_tier"] == 1
    assert final_body["is_kyc_verified"] is True
    assert final_body["liveness_score"] == 98
    assert final_body["next_step"] == "none"

    assert (
        disbursement_client.post("/disbursement-probe", headers=headers).status_code
        == 200
    )

    # Second user reusing the same sandbox NIN succeeds and flags duplicate_id_hash in audit_logs.
    user2, headers2 = _create_verified_email_user(db, email="second-user@example.com")
    assert (
        client.put(
            "/api/v1/users/me/profile",
            headers=headers2,
            json={"country": "NG", "phone_number": "08098765432"},
        ).status_code
        == 200
    )
    reuse_resp = client.post(
        "/api/v1/kyc/identity",
        headers=headers2,
        json={"id_type": "nin", "id_number": "70123456789"},
    )
    assert reuse_resp.status_code == 200
    assert reuse_resp.json()["identity_status"] == "approved"

    dup_audit = db.scalar(
        select(AuditLog).where(
            AuditLog.actor_id == user2.id,
            AuditLog.action == "kyc.identity_submitted",
        )
    )
    assert dup_audit is not None
    assert dup_audit.details is not None
    assert dup_audit.details["duplicate_id_hash"] is True


def test_liveness_rejects_non_image_and_oversized_uploads(
    client: TestClient,
    db: Session,
    fake_kyc: FakeVerificationProvider,
) -> None:
    _user, headers = _create_verified_email_user(db, email="kyc-upload@example.com")

    not_image = client.post(
        "/api/v1/kyc/liveness",
        headers=headers,
        files={"selfie": ("selfie.jpg", b"%PDF-1.7 not an image", "image/jpeg")},
    )
    assert not_image.status_code == 415

    too_big = client.post(
        "/api/v1/kyc/liveness",
        headers=headers,
        files={
            "selfie": (
                "selfie.jpg",
                b"\xff\xd8\xff" + b"0" * (5 * 1024 * 1024),
                "image/jpeg",
            )
        },
    )
    assert too_big.status_code == 413

    missing = client.post("/api/v1/kyc/liveness", headers=headers)
    assert missing.status_code == 422
