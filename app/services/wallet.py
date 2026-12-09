from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.ledger import LedgerAccount, LedgerAccountType
from app.models.split_rule import SplitRule
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.split_rule import LinkedRuleSummary
from app.schemas.wallet import WalletCreate, WalletResponse, WalletUpdate
from app.services.audit import log_audit
from app.services.ledger import (
    create_user_account,
    get_account_balance,
    get_balances_for_accounts,
)


def _get_owned_wallet(db: Session, user_id: UUID, wallet_id: UUID) -> Wallet:
    wallet = db.scalar(
        select(Wallet).where(
            Wallet.id == wallet_id,
            Wallet.user_id == user_id,
            Wallet.deleted_at.is_(None),
        )
    )
    if wallet is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Wallet not found.",
        )
    return wallet


def _get_linked_rule_for_wallet(db: Session, wallet_id: UUID) -> LinkedRuleSummary | None:
    rule = db.scalar(
        select(SplitRule).where(
            SplitRule.wallet_id == wallet_id,
            SplitRule.deleted_at.is_(None),
        )
    )
    if rule is None:
        return None
    return LinkedRuleSummary.model_validate(rule)


def _assert_unique_wallet_name(
    db: Session, user_id: UUID, name: str, *, exclude_wallet_id: UUID | None = None
) -> None:
    stmt = select(Wallet.id).where(
        Wallet.user_id == user_id,
        Wallet.deleted_at.is_(None),
        func.lower(Wallet.name) == name.lower(),
    )
    if exclude_wallet_id is not None:
        stmt = stmt.where(Wallet.id != exclude_wallet_id)
    if db.scalar(stmt) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have a wallet with this name.",
        )


def create_wallet(
    db: Session,
    *,
    user: User,
    payload: WalletCreate,
    ip_address: str | None = None,
) -> WalletResponse:
    _assert_unique_wallet_name(db, user.id, payload.name)

    ledger_account = create_user_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.USER_WALLET,
        currency=user.currency,
        name=f"wallet:{payload.name}",
    )
    wallet = Wallet(
        user_id=user.id,
        name=payload.name,
        category=payload.category.value,
        description=payload.description,
        currency=user.currency,
        target_minor=payload.target_minor,
        ledger_account_id=ledger_account.id,
    )
    try:
        with db.begin_nested():
            db.add(wallet)
            db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have a wallet with this name.",
        ) from exc

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="wallet.create",
        entity_type="wallet",
        entity_id=wallet.id,
        ip_address=ip_address,
        details={
            "name": wallet.name,
            "category": wallet.category,
            "target_minor": wallet.target_minor,
        },
    )
    db.commit()
    db.refresh(wallet)
    return WalletResponse.from_model(wallet, balance_minor=0, linked_rule=None)


def list_wallets(db: Session, *, user: User) -> list[WalletResponse]:
    wallets = db.scalars(
        select(Wallet)
        .where(Wallet.user_id == user.id, Wallet.deleted_at.is_(None))
        .order_by(Wallet.created_at.asc(), Wallet.id.asc())
    ).all()
    if not wallets:
        return []

    balances = get_balances_for_accounts(
        db, [w.ledger_account_id for w in wallets]
    )
    rules = db.scalars(
        select(SplitRule).where(
            SplitRule.wallet_id.in_([w.id for w in wallets]),
            SplitRule.deleted_at.is_(None),
        )
    ).all()
    rule_by_wallet = {r.wallet_id: LinkedRuleSummary.model_validate(r) for r in rules}

    return [
        WalletResponse.from_model(
            w,
            balance_minor=balances[w.ledger_account_id],
            linked_rule=rule_by_wallet.get(w.id),
        )
        for w in wallets
    ]


def get_wallet(db: Session, *, user: User, wallet_id: UUID) -> WalletResponse:
    wallet = _get_owned_wallet(db, user.id, wallet_id)
    balance_minor = get_account_balance(db, wallet.ledger_account_id)
    linked_rule = _get_linked_rule_for_wallet(db, wallet.id)
    return WalletResponse.from_model(
        wallet, balance_minor=balance_minor, linked_rule=linked_rule
    )


def update_wallet(
    db: Session,
    *,
    user: User,
    wallet_id: UUID,
    payload: WalletUpdate,
    ip_address: str | None = None,
) -> WalletResponse:
    wallet = _get_owned_wallet(db, user.id, wallet_id)
    fields = payload.model_fields_set

    if "name" in fields:
        if payload.name is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Wallet name cannot be null.",
            )
        _assert_unique_wallet_name(
            db, user.id, payload.name, exclude_wallet_id=wallet.id
        )
        wallet.name = payload.name

    if "category" in fields:
        if payload.category is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Wallet category cannot be null.",
            )
        wallet.category = payload.category.value

    if "description" in fields:
        wallet.description = payload.description

    if "target_minor" in fields:
        wallet.target_minor = payload.target_minor

    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have a wallet with this name.",
        ) from exc

    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="wallet.update",
        entity_type="wallet",
        entity_id=wallet.id,
        ip_address=ip_address,
        details={"updated_fields": sorted(fields)},
    )
    db.commit()
    db.refresh(wallet)

    balance_minor = get_account_balance(db, wallet.ledger_account_id)
    linked_rule = _get_linked_rule_for_wallet(db, wallet.id)
    return WalletResponse.from_model(
        wallet, balance_minor=balance_minor, linked_rule=linked_rule
    )


def delete_wallet(
    db: Session,
    *,
    user: User,
    wallet_id: UUID,
    ip_address: str | None = None,
) -> None:
    wallet = _get_owned_wallet(db, user.id, wallet_id)

    has_rule = (
        db.scalar(
            select(SplitRule.id).where(
                SplitRule.wallet_id == wallet.id,
                SplitRule.deleted_at.is_(None),
            )
        )
        is not None
    )
    if has_rule:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete wallet while a split rule is linked to it. Delete the rule first.",
        )

    # Lock the wallet's ledger account FOR UPDATE (same lock post_transaction
    # acquires) so a concurrent allocation cannot credit the wallet mid-delete.
    db.scalar(
        select(LedgerAccount.id)
        .where(LedgerAccount.id == wallet.ledger_account_id)
        .with_for_update()
    )

    balance_minor = get_account_balance(db, wallet.ledger_account_id)
    if balance_minor > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete a wallet with a non-zero balance. Move funds out first.",
        )

    wallet.deleted_at = datetime.now(UTC)
    log_audit(
        db,
        actor_type=user.role,
        actor_id=user.id,
        action="wallet.delete",
        entity_type="wallet",
        entity_id=wallet.id,
        ip_address=ip_address,
        details={"name": wallet.name},
    )
    db.commit()
