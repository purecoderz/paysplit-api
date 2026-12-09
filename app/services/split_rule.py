from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.beneficiary import Beneficiary
from app.models.split_rule import SplitRule, SplitRuleMethod, SplitRuleStatus
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.split_rule import SplitRuleCreate, SplitRuleResponse, SplitRuleUpdate
from app.services.audit import log_audit

MAX_ACTIVE_PERCENTAGE_BPS = 10_000


def _get_owned_rule(db: Session, user_id: UUID, rule_id: UUID) -> SplitRule:
    rule = db.scalar(
        select(SplitRule).where(
            SplitRule.id == rule_id,
            SplitRule.user_id == user_id,
            SplitRule.deleted_at.is_(None),
        )
    )
    if rule is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Split rule not found.",
        )
    return rule


def _verify_destination_owned_and_active(
    db: Session,
    *,
    user_id: UUID,
    wallet_id: UUID | None,
    beneficiary_id: UUID | None,
) -> None:
    if (wallet_id is None) == (beneficiary_id is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide exactly one of wallet_id or beneficiary_id.",
        )

    if wallet_id is not None:
        exists = db.scalar(
            select(Wallet.id).where(
                Wallet.id == wallet_id,
                Wallet.user_id == user_id,
                Wallet.deleted_at.is_(None),
            )
        )
        if exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Target wallet not found.",
            )
    else:
        exists = db.scalar(
            select(Beneficiary.id).where(
                Beneficiary.id == beneficiary_id,
                Beneficiary.user_id == user_id,
                Beneficiary.deleted_at.is_(None),
            )
        )
        if exists is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Target beneficiary not found.",
            )


def _assert_no_existing_rule_for_destination(
    db: Session,
    *,
    wallet_id: UUID | None,
    beneficiary_id: UUID | None,
    exclude_rule_id: UUID | None = None,
) -> None:
    if wallet_id is not None:
        stmt = select(SplitRule.id).where(
            SplitRule.wallet_id == wallet_id,
            SplitRule.deleted_at.is_(None),
        )
    else:
        stmt = select(SplitRule.id).where(
            SplitRule.beneficiary_id == beneficiary_id,
            SplitRule.deleted_at.is_(None),
        )
    if exclude_rule_id is not None:
        stmt = stmt.where(SplitRule.id != exclude_rule_id)

    if db.scalar(stmt) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A split rule already exists for this destination. "
                "Reconfigure or delete the existing rule instead."
            ),
        )


def _assert_active_percentage_cap(
    db: Session,
    *,
    user_id: UUID,
    candidate_bps: int,
    exclude_rule_id: UUID | None = None,
) -> None:
    stmt = select(func.coalesce(func.sum(SplitRule.percentage_bps), 0)).where(
        SplitRule.user_id == user_id,
        SplitRule.deleted_at.is_(None),
        SplitRule.status == SplitRuleStatus.ACTIVE.value,
        SplitRule.method == SplitRuleMethod.PERCENTAGE.value,
    )
    if exclude_rule_id is not None:
        stmt = stmt.where(SplitRule.id != exclude_rule_id)

    existing_bps = int(db.scalar(stmt) or 0)
    if existing_bps + candidate_bps > MAX_ACTIVE_PERCENTAGE_BPS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Total active percentage rules cannot exceed 100% ({MAX_ACTIVE_PERCENTAGE_BPS} bps). "
                f"Current active total: {existing_bps} bps, requested: {candidate_bps} bps."
            ),
        )


def _validate_method_and_values(
    *,
    method: SplitRuleMethod,
    fixed_amount_minor: int | None,
    percentage_bps: int | None,
) -> None:
    if method is SplitRuleMethod.FIXED:
        if fixed_amount_minor is None or fixed_amount_minor <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="fixed_amount_minor must be a positive integer for fixed rules.",
            )
        if percentage_bps is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="percentage_bps must be null for fixed rules.",
            )
    else:
        if (
            percentage_bps is None
            or percentage_bps < 1
            or percentage_bps > MAX_ACTIVE_PERCENTAGE_BPS
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="percentage_bps must be between 1 and 10000 for percentage rules.",
            )
        if fixed_amount_minor is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="fixed_amount_minor must be null for percentage rules.",
            )


def create_split_rule(
    db: Session,
    *,
    user: User,
    payload: SplitRuleCreate,
    ip_address: str | None = None,
) -> SplitRuleResponse:
    _verify_destination_owned_and_active(
        db,
        user_id=user.id,
        wallet_id=payload.wallet_id,
        beneficiary_id=payload.beneficiary_id,
    )
    _assert_no_existing_rule_for_destination(
        db,
        wallet_id=payload.wallet_id,
        beneficiary_id=payload.beneficiary_id,
    )

    rule = SplitRule(
        user_id=user.id,
        name=payload.name,
        wallet_id=payload.wallet_id,
        beneficiary_id=payload.beneficiary_id,
        method=payload.method.value,
        fixed_amount_minor=payload.fixed_amount_minor,
        percentage_bps=payload.percentage_bps,
        priority=payload.priority,
        status=SplitRuleStatus.DRAFT.value,
    )
    try:
        with db.begin_nested():
            db.add(rule)
            db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A split rule already exists for this destination. "
                "Reconfigure or delete the existing rule instead."
            ),
        ) from exc

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="split_rule.create",
        entity_type="split_rule",
        entity_id=rule.id,
        ip_address=ip_address,
        details={
            "name": rule.name,
            "method": rule.method,
            "priority": rule.priority,
            "status": rule.status,
            "wallet_id": rule.wallet_id,
            "beneficiary_id": rule.beneficiary_id,
        },
    )
    db.commit()
    db.refresh(rule)
    return SplitRuleResponse.from_model(rule)


def list_split_rules(
    db: Session, *, user: User, status_filter: str = "all"
) -> list[SplitRuleResponse]:
    stmt = select(SplitRule).where(
        SplitRule.user_id == user.id,
        SplitRule.deleted_at.is_(None),
    )
    if status_filter != "all":
        try:
            resolved_status = SplitRuleStatus(status_filter)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid status filter. Use all, draft, active, or paused.",
            ) from exc
        stmt = stmt.where(SplitRule.status == resolved_status.value)

    rules = db.scalars(
        stmt.order_by(
            SplitRule.priority.asc(),
            SplitRule.created_at.asc(),
            SplitRule.id.asc(),
        )
    ).all()
    return [SplitRuleResponse.from_model(r) for r in rules]


def get_split_rule(
    db: Session, *, user: User, rule_id: UUID
) -> SplitRuleResponse:
    rule = _get_owned_rule(db, user.id, rule_id)
    return SplitRuleResponse.from_model(rule)


def update_split_rule(
    db: Session,
    *,
    user: User,
    rule_id: UUID,
    payload: SplitRuleUpdate,
    ip_address: str | None = None,
) -> SplitRuleResponse:
    rule = _get_owned_rule(db, user.id, rule_id)
    fields = payload.model_fields_set

    new_wallet_id = payload.wallet_id if "wallet_id" in fields else rule.wallet_id
    new_beneficiary_id = (
        payload.beneficiary_id if "beneficiary_id" in fields else rule.beneficiary_id
    )
    # Always verify target destination belongs to user and is not soft-deleted.
    _verify_destination_owned_and_active(
        db,
        user_id=user.id,
        wallet_id=new_wallet_id,
        beneficiary_id=new_beneficiary_id,
    )

    destination_changed = (
        new_wallet_id != rule.wallet_id or new_beneficiary_id != rule.beneficiary_id
    )
    if destination_changed:
        _assert_no_existing_rule_for_destination(
            db,
            wallet_id=new_wallet_id,
            beneficiary_id=new_beneficiary_id,
            exclude_rule_id=rule.id,
        )

    if "method" in fields:
        if payload.method is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="method cannot be null.",
            )
        new_method = payload.method
    else:
        new_method = SplitRuleMethod(rule.method)

    new_fixed = (
        payload.fixed_amount_minor
        if "fixed_amount_minor" in fields
        else rule.fixed_amount_minor
    )
    new_bps = (
        payload.percentage_bps if "percentage_bps" in fields else rule.percentage_bps
    )
    # If switching method without explicitly nulling the old value column, clear it.
    if new_method is SplitRuleMethod.FIXED and "percentage_bps" not in fields:
        new_bps = None
    elif new_method is SplitRuleMethod.PERCENTAGE and "fixed_amount_minor" not in fields:
        new_fixed = None

    _validate_method_and_values(
        method=new_method,
        fixed_amount_minor=new_fixed,
        percentage_bps=new_bps,
    )

    # Editing an active rule must preserve the 10000 bps cap across active rules.
    if (
        rule.status == SplitRuleStatus.ACTIVE.value
        and new_method is SplitRuleMethod.PERCENTAGE
        and new_bps is not None
    ):
        _assert_active_percentage_cap(
            db,
            user_id=user.id,
            candidate_bps=new_bps,
            exclude_rule_id=rule.id,
        )

    if "name" in fields:
        if payload.name is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="name cannot be null.",
            )
        rule.name = payload.name

    if "priority" in fields:
        if payload.priority is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="priority cannot be null.",
            )
        rule.priority = payload.priority

    rule.wallet_id = new_wallet_id
    rule.beneficiary_id = new_beneficiary_id
    rule.method = new_method.value
    rule.fixed_amount_minor = new_fixed
    rule.percentage_bps = new_bps

    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A split rule already exists for this destination. "
                "Reconfigure or delete the existing rule instead."
            ),
        ) from exc

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="split_rule.update",
        entity_type="split_rule",
        entity_id=rule.id,
        ip_address=ip_address,
        details={"updated_fields": sorted(fields)},
    )
    db.commit()
    db.refresh(rule)
    return SplitRuleResponse.from_model(rule)


def activate_split_rule(
    db: Session,
    *,
    user: User,
    rule_id: UUID,
    ip_address: str | None = None,
) -> SplitRuleResponse:
    rule = _get_owned_rule(db, user.id, rule_id)
    if rule.status == SplitRuleStatus.PAUSED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Rule is paused. Use /resume to reactivate it.",
        )
    if rule.status == SplitRuleStatus.ACTIVE.value:
        return SplitRuleResponse.from_model(rule)

    _verify_destination_owned_and_active(
        db,
        user_id=user.id,
        wallet_id=rule.wallet_id,
        beneficiary_id=rule.beneficiary_id,
    )
    if (
        rule.method == SplitRuleMethod.PERCENTAGE.value
        and rule.percentage_bps is not None
    ):
        _assert_active_percentage_cap(
            db,
            user_id=user.id,
            candidate_bps=rule.percentage_bps,
            exclude_rule_id=rule.id,
        )

    rule.status = SplitRuleStatus.ACTIVE.value
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="split_rule.activate",
        entity_type="split_rule",
        entity_id=rule.id,
        ip_address=ip_address,
        details={"previous_status": SplitRuleStatus.DRAFT.value},
    )
    db.commit()
    db.refresh(rule)
    return SplitRuleResponse.from_model(rule)


def pause_split_rule(
    db: Session,
    *,
    user: User,
    rule_id: UUID,
    ip_address: str | None = None,
) -> SplitRuleResponse:
    rule = _get_owned_rule(db, user.id, rule_id)
    if rule.status == SplitRuleStatus.DRAFT.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Draft rules cannot be paused. Activate the rule first.",
        )
    if rule.status == SplitRuleStatus.PAUSED.value:
        return SplitRuleResponse.from_model(rule)

    rule.status = SplitRuleStatus.PAUSED.value
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="split_rule.pause",
        entity_type="split_rule",
        entity_id=rule.id,
        ip_address=ip_address,
        details={"previous_status": SplitRuleStatus.ACTIVE.value},
    )
    db.commit()
    db.refresh(rule)
    return SplitRuleResponse.from_model(rule)


def resume_split_rule(
    db: Session,
    *,
    user: User,
    rule_id: UUID,
    ip_address: str | None = None,
) -> SplitRuleResponse:
    rule = _get_owned_rule(db, user.id, rule_id)
    if rule.status == SplitRuleStatus.DRAFT.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Draft rules cannot be resumed. Use /activate instead.",
        )
    if rule.status == SplitRuleStatus.ACTIVE.value:
        return SplitRuleResponse.from_model(rule)

    _verify_destination_owned_and_active(
        db,
        user_id=user.id,
        wallet_id=rule.wallet_id,
        beneficiary_id=rule.beneficiary_id,
    )
    if (
        rule.method == SplitRuleMethod.PERCENTAGE.value
        and rule.percentage_bps is not None
    ):
        _assert_active_percentage_cap(
            db,
            user_id=user.id,
            candidate_bps=rule.percentage_bps,
            exclude_rule_id=rule.id,
        )

    rule.status = SplitRuleStatus.ACTIVE.value
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="split_rule.resume",
        entity_type="split_rule",
        entity_id=rule.id,
        ip_address=ip_address,
        details={"previous_status": SplitRuleStatus.PAUSED.value},
    )
    db.commit()
    db.refresh(rule)
    return SplitRuleResponse.from_model(rule)


def delete_split_rule(
    db: Session,
    *,
    user: User,
    rule_id: UUID,
    ip_address: str | None = None,
) -> None:
    rule = _get_owned_rule(db, user.id, rule_id)
    rule.deleted_at = datetime.now(UTC)
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="split_rule.delete",
        entity_type="split_rule",
        entity_id=rule.id,
        ip_address=ip_address,
        details={"name": rule.name, "status": rule.status},
    )
    db.commit()
