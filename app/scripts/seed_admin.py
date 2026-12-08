import sys
from datetime import UTC, datetime

from pydantic import EmailStr, TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import database
from app.core.config import settings
from app.core.security import hash_password
from app.models.audit_log import AuditActorType
from app.models.user import User, UserRole
from app.schemas.auth import validate_password_strength
from app.services.audit import log_audit

_email_adapter = TypeAdapter(EmailStr)


def seed_admin_user(
    db: Session,
    *,
    email: str,
    password: str,
    first_name: str = "PaySplit",
    last_name: str = "Admin",
) -> tuple[User, bool]:
    normalized_email = str(_email_adapter.validate_python(email.strip())).lower()
    if not (8 <= len(password) <= 128):
        raise ValueError("ADMIN_PASSWORD must be between 8 and 128 characters.")
    validate_password_strength(password)

    now = datetime.now(UTC)
    existing = db.scalar(select(User).where(User.email == normalized_email))

    if existing is None:
        admin = User(
            email=normalized_email,
            hashed_password=hash_password(password),
            first_name=first_name.strip() or "PaySplit",
            last_name=last_name.strip() or "Admin",
            role=UserRole.ADMIN.value,
            is_active=True,
            email_verified_at=now,
        )
        db.add(admin)
        db.flush()
        log_audit(
            db,
            actor_type=AuditActorType.SYSTEM,
            action="admin.seeded",
            entity_type="user",
            entity_id=admin.id,
            details={"created": True},
        )
        db.commit()
        db.refresh(admin)
        return admin, True

    changed = False
    if existing.role != UserRole.ADMIN.value:
        existing.role = UserRole.ADMIN.value
        changed = True
    if existing.email_verified_at is None:
        existing.email_verified_at = now
        changed = True
    if not existing.is_active:
        existing.is_active = True
        changed = True

    if changed:
        log_audit(
            db,
            actor_type=AuditActorType.SYSTEM,
            action="admin.promoted",
            entity_type="user",
            entity_id=existing.id,
        )
        db.commit()
        db.refresh(existing)

    return existing, changed


def main() -> None:
    if not settings.ADMIN_EMAIL or not settings.ADMIN_PASSWORD:
        print(
            "Error: ADMIN_EMAIL and ADMIN_PASSWORD must be set in environment/.env.",
            file=sys.stderr,
        )
        sys.exit(1)

    with database.SessionLocal() as db:
        admin, changed = seed_admin_user(
            db,
            email=settings.ADMIN_EMAIL,
            password=settings.ADMIN_PASSWORD,
            first_name=settings.ADMIN_FIRST_NAME,
            last_name=settings.ADMIN_LAST_NAME,
        )

    status_label = "created/updated" if changed else "already up to date"
    print(f"Admin user {admin.email} ({admin.id}): {status_label}")


if __name__ == "__main__":
    main()
