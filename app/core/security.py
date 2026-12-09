import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import jwt
from jwt.exceptions import InvalidTokenError
from pwdlib import PasswordHash

from app.core.config import settings

password_hash = PasswordHash.recommended()


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return password_hash.verify(plain_password, hashed_password)


def create_access_token(user_id: UUID, role: str) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "role": role,
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    payload = jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[settings.ALGORITHM],
        options={"require": ["exp", "iat", "sub"]},
    )
    if payload.get("type") != "access" or not payload.get("sub"):
        raise InvalidTokenError("Invalid access token payload")
    return payload


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token() -> tuple[str, str]:
    raw_token = secrets.token_urlsafe(32)
    return raw_token, hash_token(raw_token)


def hash_otp_code(token_id: UUID, code: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        f"{token_id}:{code}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def generate_otp_code(token_id: UUID) -> tuple[str, str]:
    code = f"{secrets.randbelow(1_000_000):06d}"
    return code, hash_otp_code(token_id, code)


def verify_otp_code(*, token_id: UUID, code: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_otp_code(token_id, code), expected_hash)


def mask_identifier(raw_id: str, *, visible_trailing: int = 4) -> str:
    cleaned = raw_id.strip()
    if len(cleaned) <= visible_trailing:
        return "*" * len(cleaned)
    masked_len = len(cleaned) - visible_trailing
    return ("*" * masked_len) + cleaned[-visible_trailing:]


def hash_identifier(*, country: str, id_type: str, raw_id: str) -> str:
    message = f"{country.strip().upper()}:{id_type.strip().lower()}:{raw_id.strip()}"
    return hmac.new(
        settings.KYC_HASH_KEY.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
