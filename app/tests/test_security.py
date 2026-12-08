import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from jwt.exceptions import InvalidTokenError

from app.core.config import settings
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_token,
    hash_password,
    hash_token,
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
