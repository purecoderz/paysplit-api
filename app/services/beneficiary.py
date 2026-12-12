from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.beneficiary import Beneficiary
from app.models.split_rule import SplitRule
from app.models.user import User
from app.schemas.beneficiary import (
    BeneficiaryCreate,
    BeneficiaryDetailResponse,
    BeneficiaryResponse,
    BeneficiaryUpdate,
)
from app.schemas.split_rule import LinkedRuleSummary
from app.services.audit import log_audit


def _get_owned_beneficiary(
    db: Session, user_id: UUID, beneficiary_id: UUID
) -> Beneficiary:
    beneficiary = db.scalar(
        select(Beneficiary).where(
            Beneficiary.id == beneficiary_id,
            Beneficiary.user_id == user_id,
            Beneficiary.deleted_at.is_(None),
        )
    )
    if beneficiary is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Beneficiary not found.",
        )
    return beneficiary


def _get_linked_rule_for_beneficiary(
    db: Session, beneficiary_id: UUID
) -> LinkedRuleSummary | None:
    rule = db.scalar(
        select(SplitRule).where(
            SplitRule.beneficiary_id == beneficiary_id,
            SplitRule.deleted_at.is_(None),
        )
    )
    if rule is None:
        return None
    return LinkedRuleSummary.model_validate(rule)


def create_beneficiary(
    db: Session,
    *,
    user: User,
    payload: BeneficiaryCreate,
    ip_address: str | None = None,
) -> BeneficiaryResponse:
    beneficiary = Beneficiary(
        user_id=user.id,
        name=payload.name,
        category=payload.category.value,
        bank_name=payload.bank_name,
        bank_code=payload.bank_code,
        account_number=payload.account_number,
        account_name=payload.account_name,
        narration=payload.narration,
        currency=user.currency,
    )
    db.add(beneficiary)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A beneficiary with this bank and account number already exists.",
        ) from exc

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="beneficiary.create",
        entity_type="beneficiary",
        entity_id=beneficiary.id,
        ip_address=ip_address,
        details={
            "name": beneficiary.name,
            "category": beneficiary.category,
            "bank_code": beneficiary.bank_code,
            "account_number_masked": beneficiary.account_number_masked,
        },
    )
    db.commit()
    db.refresh(beneficiary)
    return BeneficiaryResponse.from_model(beneficiary)


def list_beneficiaries(db: Session, *, user: User) -> list[BeneficiaryResponse]:
    rows = db.scalars(
        select(Beneficiary)
        .where(Beneficiary.user_id == user.id, Beneficiary.deleted_at.is_(None))
        .order_by(Beneficiary.created_at.asc(), Beneficiary.id.asc())
    ).all()
    return [BeneficiaryResponse.from_model(b) for b in rows]


def get_beneficiary(
    db: Session, *, user: User, beneficiary_id: UUID
) -> BeneficiaryDetailResponse:
    beneficiary = _get_owned_beneficiary(db, user.id, beneficiary_id)
    linked_rule = _get_linked_rule_for_beneficiary(db, beneficiary.id)
    return BeneficiaryDetailResponse.from_model_with_rule(
        beneficiary, linked_rule=linked_rule
    )


def update_beneficiary(
    db: Session,
    *,
    user: User,
    beneficiary_id: UUID,
    payload: BeneficiaryUpdate,
    ip_address: str | None = None,
) -> BeneficiaryDetailResponse:
    beneficiary = _get_owned_beneficiary(db, user.id, beneficiary_id)
    fields = payload.model_fields_set

    for non_null_field in ("name", "bank_name", "bank_code", "account_number"):
        if non_null_field in fields:
            val = getattr(payload, non_null_field)
            if val is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{non_null_field} cannot be null.",
                )
            setattr(beneficiary, non_null_field, val)

    if "category" in fields:
        if payload.category is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="category cannot be null.",
            )
        beneficiary.category = payload.category.value

    if "account_name" in fields:
        beneficiary.account_name = payload.account_name

    if "narration" in fields:
        beneficiary.narration = payload.narration

    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A beneficiary with this bank and account number already exists.",
        ) from exc
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="beneficiary.update",
        entity_type="beneficiary",
        entity_id=beneficiary.id,
        ip_address=ip_address,
        details={
            "updated_fields": sorted(fields),
            "account_number_masked": beneficiary.account_number_masked,
        },
    )
    db.commit()
    db.refresh(beneficiary)

    linked_rule = _get_linked_rule_for_beneficiary(db, beneficiary.id)
    return BeneficiaryDetailResponse.from_model_with_rule(
        beneficiary, linked_rule=linked_rule
    )


def delete_beneficiary(
    db: Session,
    *,
    user: User,
    beneficiary_id: UUID,
    ip_address: str | None = None,
) -> None:
    beneficiary = _get_owned_beneficiary(db, user.id, beneficiary_id)

    has_rule = (
        db.scalar(
            select(SplitRule.id).where(
                SplitRule.beneficiary_id == beneficiary.id,
                SplitRule.deleted_at.is_(None),
            )
        )
        is not None
    )
    if has_rule:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete beneficiary while a split rule is linked to it. Delete the rule first.",
        )

    beneficiary.deleted_at = datetime.now(UTC)
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="beneficiary.delete",
        entity_type="beneficiary",
        entity_id=beneficiary.id,
        ip_address=ip_address,
        details={
            "name": beneficiary.name,
            "account_number_masked": beneficiary.account_number_masked,
        },
    )
    db.commit()
