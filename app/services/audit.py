import json
import logging
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core import database
from app.models.audit_log import AuditActorType, AuditLog

logger = logging.getLogger(__name__)

_SAFE_KEYS = {"token_type", "token_id"}
_SENSITIVE_EXACT = {"bvn", "nin", "otp", "otp_code", "code", "pin", "cvv", "account_number"}
_SENSITIVE_PARTS = ("password", "token", "secret", "authorization", "api_key")


def _is_sensitive(key: str) -> bool:
    key = key.lower()
    if key in _SAFE_KEYS:
        return False
    return key in _SENSITIVE_EXACT or any(part in key for part in _SENSITIVE_PARTS)


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: "[redacted]" if _is_sensitive(str(k)) else _scrub(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_scrub(item) for item in value]
    return value


def _clean_details(details: dict[str, Any] | None) -> dict[str, Any] | None:
    if details is None:
        return None
    return json.loads(json.dumps(_scrub(details), default=str))


def get_client_ip(request: Request | None) -> str | None:
    if request is None or request.client is None or not request.client.host:
        return None
    return request.client.host[:45]


def log_audit(
    db: Session,
    *,
    actor_type: AuditActorType | str,
    action: str,
    actor_id: UUID | None = None,
    entity_type: str | None = None,
    entity_id: UUID | str | None = None,
    ip_address: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor_id=actor_id,
        actor_type=AuditActorType(actor_type).value,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        ip_address=ip_address[:45] if ip_address is not None else None,
        details=_clean_details(details),
    )
    db.add(entry)
    return entry


def log_security_event(
    *,
    actor_type: AuditActorType | str,
    action: str,
    actor_id: UUID | None = None,
    entity_type: str | None = None,
    entity_id: UUID | str | None = None,
    ip_address: str | None = None,
    details: dict[str, Any] | None = None,
    session_factory: sessionmaker[Session] | None = None,
) -> None:
    resolved_actor_type = AuditActorType(actor_type)
    factory = session_factory or database.SessionLocal
    try:
        with factory() as audit_db:
            log_audit(
                audit_db,
                actor_type=resolved_actor_type,
                action=action,
                actor_id=actor_id,
                entity_type=entity_type,
                entity_id=entity_id,
                ip_address=ip_address,
                details=details,
            )
            audit_db.commit()
    except SQLAlchemyError:
        logger.exception("Failed to persist security audit event: %s", action)
