import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from jwt.exceptions import InvalidTokenError
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_otp_code,
    generate_token,
    hash_identifier,
    hash_password,
    hash_token,
    mask_identifier,
    verify_otp_code,
    verify_password,
)


def test_password_hash_and_verify() -> None:
    hashed = hash_password("StrongPass123!")
    assert hashed.startswith("$argon2id$")
    assert verify_password("StrongPass123!", hashed) is True
    assert verify_password("WrongPass123!", hashed) is False


def test_access_token_roundtrip() -> None:
    user_id = uuid.uuid4()
    token = create_access_token(user_id=user_id, role="customer")
    payload = decode_access_token(token)

    assert payload["sub"] == str(user_id)
    assert payload["role"] == "customer"
    assert payload["type"] == "access"


def test_decode_access_token_rejects_expired_token() -> None:
    now = datetime.now(UTC)
    expired_payload = {
        "sub": str(uuid.uuid4()),
        "role": "customer",
        "type": "access",
        "iat": now - timedelta(minutes=10),
        "exp": now - timedelta(minutes=1),
    }
    token = jwt.encode(
        expired_payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM
    )

    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_decode_access_token_rejects_wrong_token_type() -> None:
    now = datetime.now(UTC)
    wrong_type_payload = {
        "sub": str(uuid.uuid4()),
        "role": "customer",
        "type": "refresh",
        "iat": now,
        "exp": now + timedelta(minutes=10),
    }
    token = jwt.encode(
        wrong_type_payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM
    )

    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_decode_access_token_rejects_missing_subject() -> None:
    now = datetime.now(UTC)
    no_sub_payload = {
        "role": "customer",
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=10),
    }
    token = jwt.encode(
        no_sub_payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM
    )

    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_decode_access_token_rejects_invalid_signature() -> None:
    now = datetime.now(UTC)
    payload = {
        "sub": str(uuid.uuid4()),
        "role": "customer",
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=10),
    }
    token = jwt.encode(
        payload,
        "different-secret-key-at-least-32-bytes-long",
        algorithm=settings.ALGORITHM,
    )

    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_generate_and_hash_opaque_token() -> None:
    raw_1, digest_1 = generate_token()
    raw_2, digest_2 = generate_token()

    assert raw_1 != digest_1
    assert len(digest_1) == 64
    assert hash_token(raw_1) == digest_1
    assert raw_1 != raw_2
    assert digest_1 != digest_2


def test_generate_and_verify_otp_code() -> None:
    token_id_1 = uuid.uuid4()
    token_id_2 = uuid.uuid4()
    code, digest = generate_otp_code(token_id_1)

    assert len(code) == 6 and code.isdigit()
    assert len(digest) == 64
    assert verify_otp_code(token_id=token_id_1, code=code, expected_hash=digest) is True
    assert (
        verify_otp_code(token_id=token_id_1, code="000000" if code != "000000" else "999999", expected_hash=digest)
        is False
    )
    assert verify_otp_code(token_id=token_id_2, code=code, expected_hash=digest) is False


def test_settings_enforces_secret_key_strength_and_hides_repr() -> None:
    assert settings.SECRET_KEY not in repr(settings)
    assert settings.KYC_HASH_KEY not in repr(settings)
    assert settings.DATABASE_URL not in repr(settings)

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            DATABASE_URL="postgresql+psycopg2://u:p@localhost:5432/db",
            SECRET_KEY="too-short",
            KYC_HASH_KEY="b" * 32,
        )

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            DATABASE_URL="postgresql+psycopg2://u:p@localhost:5432/db",
            SECRET_KEY="a" * 32,
            KYC_HASH_KEY="too-short",
        )

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            DATABASE_URL="postgresql+psycopg2://u:p@localhost:5432/db",
            SECRET_KEY="a" * 32,
            KYC_HASH_KEY="b" * 32,
            ALGORITHM="none",  # type: ignore[arg-type]
        )


def test_mask_and_hash_identifier() -> None:
    assert mask_identifier("22222222222") == "*******2222"
    assert mask_identifier("70123456789") == "*******6789"
    assert mask_identifier("1234") == "****"

    digest = hash_identifier(country="ng", id_type="BVN", raw_id=" 22222222222 ")
    assert len(digest) == 64
    assert digest == hash_identifier(country="NG", id_type="bvn", raw_id="22222222222")
    assert digest != hash_identifier(country="NG", id_type="nin", raw_id="22222222222")
