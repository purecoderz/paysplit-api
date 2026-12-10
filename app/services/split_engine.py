"""Pure, vendor-agnostic salary split engine.

Zero third-party vendor imports. All money calculations use integer minor units
and deterministic floor rounding for percentages against the original eligible
salary amount.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.core.limits import get_tier_limits
from app.models.audit_log import AuditActorType
from app.models.beneficiary import Beneficiary
from app.models.ledger import LedgerAccountType, PostingDirection
from app.models.salary_account import SalaryAccount, SalaryAccountStatus
from app.models.salary_inflow import SalaryInflow
from app.models.split_execution import (
    SplitAllocation,
    SplitAllocationStatus,
    SplitDestinationType,
    SplitExecution,
    SplitExecutionStatus,
    SplitTriggerType,
)
from app.models.split_rule import SplitRule, SplitRuleMethod, SplitRuleStatus
from app.models.user import KycStatus, User
from app.models.wallet import Wallet
from app.schemas.split import SplitPreviewItemResponse, SplitPreviewResponse
from app.services.audit import log_audit
from app.services.ledger import (
    PostingLine,
    get_account_balance,
    get_balances_for_accounts,
    get_or_create_user_singleton_account,
    post_transaction,
)
from app.services.transfers import get_user_disbursement_usage_minor


def compute_requested_amount_minor(
    source_amount_minor: int,
    *,
    method: str,
    fixed_amount_minor: int | None,
    percentage_bps: int | None,
) -> int:
    if method == SplitRuleMethod.FIXED.value:
        assert fixed_amount_minor is not None
        return fixed_amount_minor
    if method == SplitRuleMethod.PERCENTAGE.value:
        assert percentage_bps is not None
        return (source_amount_minor * percentage_bps) // 10_000
    raise ValueError(f"Unsupported split rule method: {method!r}")


def compute_overall_execution_status(
    allocation_statuses: Sequence[str],
) -> SplitExecutionStatus:
    if any(
        s in (SplitAllocationStatus.PENDING.value, SplitAllocationStatus.RETRYING.value)
        for s in allocation_statuses
    ):
        return SplitExecutionStatus.PENDING
    if allocation_statuses and all(
        s == SplitAllocationStatus.SUCCESS.value for s in allocation_statuses
    ):
        return SplitExecutionStatus.SUCCESSFUL
    if any(s == SplitAllocationStatus.SUCCESS.value for s in allocation_statuses):
        return SplitExecutionStatus.PARTIALLY_COMPLETED
    return SplitExecutionStatus.FAILED


def _current_pay_cycle(user_timezone: str | None) -> str:
    tz_name = (user_timezone or "Africa/Lagos").strip() or "Africa/Lagos"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("Africa/Lagos")
    return datetime.now(UTC).astimezone(tz).strftime("%Y-%m")


@dataclass(slots=True)
class _EvaluatedRule:
    rule: SplitRule
    destination_type: SplitDestinationType
    wallet: Wallet | None
    beneficiary: Beneficiary | None
    destination_name: str
    allocation_value: int
    requested_amount_minor: int
    available_before_minor: int
    allocated_amount_minor: int
    status: SplitAllocationStatus
    skip_reason: str | None


def _load_active_rules_and_destinations(
    db: Session,
    user_id: uuid.UUID,
) -> tuple[list[SplitRule], dict[uuid.UUID, Wallet], dict[uuid.UUID, Beneficiary]]:
    rules = list(
        db.scalars(
            select(SplitRule)
            .where(
                SplitRule.user_id == user_id,
                SplitRule.status == SplitRuleStatus.ACTIVE.value,
                SplitRule.deleted_at.is_(None),
            )
            .order_by(
                SplitRule.priority.asc(),
                SplitRule.created_at.asc(),
                SplitRule.id.asc(),
            )
        ).all()
    )
    wallet_ids = [r.wallet_id for r in rules if r.wallet_id is not None]
    beneficiary_ids = [r.beneficiary_id for r in rules if r.beneficiary_id is not None]

    wallets: dict[uuid.UUID, Wallet] = {}
    if wallet_ids:
        for w in db.scalars(
            select(Wallet).where(
                Wallet.id.in_(wallet_ids),
                Wallet.user_id == user_id,
                Wallet.deleted_at.is_(None),
            )
        ).all():
            wallets[w.id] = w

    beneficiaries: dict[uuid.UUID, Beneficiary] = {}
    if beneficiary_ids:
        for b in db.scalars(
            select(Beneficiary).where(
                Beneficiary.id.in_(beneficiary_ids),
                Beneficiary.user_id == user_id,
                Beneficiary.deleted_at.is_(None),
            )
        ).all():
            beneficiaries[b.id] = b

    return rules, wallets, beneficiaries


def _evaluate_rules(
    db: Session,
    *,
    user: User,
    source_amount_minor: int,
    rules: Sequence[SplitRule],
    wallets: dict[uuid.UUID, Wallet],
    beneficiaries: dict[uuid.UUID, Beneficiary],
) -> tuple[list[_EvaluatedRule], int, int, int, SplitExecutionStatus]:
    tier_limits = get_tier_limits(user.kyc_tier)
    wallet_ledger_ids = [w.ledger_account_id for w in wallets.values()]
    wallet_balances = (
        get_balances_for_accounts(db, wallet_ledger_ids) if wallet_ledger_ids else {}
    )
    daily_used_minor, monthly_used_minor = get_user_disbursement_usage_minor(
        db, user_id=user.id, user_timezone=user.timezone
    )

    remaining = source_amount_minor
    total_wallet = 0
    total_beneficiary = 0
    evaluated: list[_EvaluatedRule] = []

    for rule in rules:
        if rule.wallet_id is not None:
            wallet = wallets.get(rule.wallet_id)
            if wallet is None:
                continue
            dest_type = SplitDestinationType.WALLET
            beneficiary = None
            dest_name = wallet.name
        else:
            assert rule.beneficiary_id is not None
            beneficiary = beneficiaries.get(rule.beneficiary_id)
            if beneficiary is None:
                continue
            dest_type = SplitDestinationType.BENEFICIARY
            wallet = None
            dest_name = beneficiary.name

        alloc_value = (
            rule.fixed_amount_minor
            if rule.method == SplitRuleMethod.FIXED.value
            else rule.percentage_bps
        )
        assert alloc_value is not None

        requested = compute_requested_amount_minor(
            source_amount_minor,
            method=rule.method,
            fixed_amount_minor=rule.fixed_amount_minor,
            percentage_bps=rule.percentage_bps,
        )
        available_before = remaining

        if requested == 0:
            evaluated.append(
                _EvaluatedRule(
                    rule=rule,
                    destination_type=dest_type,
                    wallet=wallet,
                    beneficiary=beneficiary,
                    destination_name=dest_name,
                    allocation_value=alloc_value,
                    requested_amount_minor=0,
                    available_before_minor=available_before,
                    allocated_amount_minor=0,
                    status=SplitAllocationStatus.SKIPPED,
                    skip_reason="rounded_to_zero",
                )
            )
            continue

        if requested > remaining:
            evaluated.append(
                _EvaluatedRule(
                    rule=rule,
                    destination_type=dest_type,
                    wallet=wallet,
                    beneficiary=beneficiary,
                    destination_name=dest_name,
                    allocation_value=alloc_value,
                    requested_amount_minor=requested,
                    available_before_minor=available_before,
                    allocated_amount_minor=0,
                    status=SplitAllocationStatus.SKIPPED,
                    skip_reason="insufficient_funds",
                )
            )
            continue

        if not tier_limits.can_disburse:
            evaluated.append(
                _EvaluatedRule(
                    rule=rule,
                    destination_type=dest_type,
                    wallet=wallet,
                    beneficiary=beneficiary,
                    destination_name=dest_name,
                    allocation_value=alloc_value,
                    requested_amount_minor=requested,
                    available_before_minor=available_before,
                    allocated_amount_minor=0,
                    status=SplitAllocationStatus.SKIPPED,
                    skip_reason="tier_disbursement_blocked",
                )
            )
            continue

        if dest_type == SplitDestinationType.WALLET:
            assert wallet is not None
            current_bal = wallet_balances.get(wallet.ledger_account_id, 0)
            if current_bal + requested > tier_limits.max_wallet_balance_minor:
                evaluated.append(
                    _EvaluatedRule(
                        rule=rule,
                        destination_type=dest_type,
                        wallet=wallet,
                        beneficiary=None,
                        destination_name=dest_name,
                        allocation_value=alloc_value,
                        requested_amount_minor=requested,
                        available_before_minor=available_before,
                        allocated_amount_minor=0,
                        status=SplitAllocationStatus.SKIPPED,
                        skip_reason="wallet_balance_limit_exceeded",
                    )
                )
                continue
            wallet_balances[wallet.ledger_account_id] = current_bal + requested
            remaining -= requested
            total_wallet += requested
            evaluated.append(
                _EvaluatedRule(
                    rule=rule,
                    destination_type=dest_type,
                    wallet=wallet,
                    beneficiary=None,
                    destination_name=dest_name,
                    allocation_value=alloc_value,
                    requested_amount_minor=requested,
                    available_before_minor=available_before,
                    allocated_amount_minor=requested,
                    status=SplitAllocationStatus.SUCCESS,
                    skip_reason=None,
                )
            )
        else:
            if requested > tier_limits.max_single_transfer_minor:
                evaluated.append(
                    _EvaluatedRule(
                        rule=rule,
                        destination_type=dest_type,
                        wallet=None,
                        beneficiary=beneficiary,
                        destination_name=dest_name,
                        allocation_value=alloc_value,
                        requested_amount_minor=requested,
                        available_before_minor=available_before,
                        allocated_amount_minor=0,
                        status=SplitAllocationStatus.SKIPPED,
                        skip_reason="single_transfer_limit_exceeded",
                    )
                )
                continue
            if daily_used_minor + requested > tier_limits.max_daily_disbursement_minor:
                evaluated.append(
                    _EvaluatedRule(
                        rule=rule,
                        destination_type=dest_type,
                        wallet=None,
                        beneficiary=beneficiary,
                        destination_name=dest_name,
                        allocation_value=alloc_value,
                        requested_amount_minor=requested,
                        available_before_minor=available_before,
                        allocated_amount_minor=0,
                        status=SplitAllocationStatus.SKIPPED,
                        skip_reason="daily_disbursement_limit_exceeded",
                    )
                )
                continue
            if monthly_used_minor + requested > tier_limits.max_monthly_disbursement_minor:
                evaluated.append(
                    _EvaluatedRule(
                        rule=rule,
                        destination_type=dest_type,
                        wallet=None,
                        beneficiary=beneficiary,
                        destination_name=dest_name,
                        allocation_value=alloc_value,
                        requested_amount_minor=requested,
                        available_before_minor=available_before,
                        allocated_amount_minor=0,
                        status=SplitAllocationStatus.SKIPPED,
                        skip_reason="monthly_disbursement_limit_exceeded",
                    )
                )
                continue
            daily_used_minor += requested
            monthly_used_minor += requested
            remaining -= requested
            total_beneficiary += requested
            evaluated.append(
                _EvaluatedRule(
                    rule=rule,
                    destination_type=dest_type,
                    wallet=None,
                    beneficiary=beneficiary,
                    destination_name=dest_name,
                    allocation_value=alloc_value,
                    requested_amount_minor=requested,
                    available_before_minor=available_before,
                    allocated_amount_minor=requested,
                    status=SplitAllocationStatus.PENDING,
                    skip_reason=None,
                )
            )

    overall_status = compute_overall_execution_status([e.status.value for e in evaluated])
    return evaluated, total_wallet, total_beneficiary, remaining, overall_status


def _persist_split_execution(
    db: Session,
    *,
    user: User,
    salary_account: SalaryAccount,
    inflows_to_consume: Sequence[SalaryInflow],
    salary_inflow_id: uuid.UUID | None,
    pay_cycle: str,
    trigger_type: SplitTriggerType,
    idempotency_key: str,
    source_amount_minor: int,
    evaluated: Sequence[_EvaluatedRule],
    total_wallet: int,
    total_beneficiary: int,
    remaining: int,
    overall_status: SplitExecutionStatus,
    actor_type: AuditActorType,
    ip_address: str | None,
) -> SplitExecution:
    now = datetime.now(UTC)
    execution_id = uuid.uuid4()
    reference = f"SPL-{execution_id.hex[:16].upper()}"

    execution = SplitExecution(
        id=execution_id,
        reference=reference,
        idempotency_key=idempotency_key[:128],
        user_id=user.id,
        salary_inflow_id=salary_inflow_id,
        pay_cycle=pay_cycle,
        currency=salary_account.currency,
        trigger_type=trigger_type.value,
        source_amount_minor=source_amount_minor,
        total_wallet_allocated_minor=total_wallet,
        total_beneficiary_allocated_minor=total_beneficiary,
        remaining_amount_minor=remaining,
        status=overall_status.value,
        started_at=now,
        completed_at=(
            None if overall_status == SplitExecutionStatus.PENDING else now
        ),
    )
    db.add(execution)
    db.flush()

    transfer_in_transit_account = None
    if any(
        e.destination_type == SplitDestinationType.BENEFICIARY
        and e.allocated_amount_minor > 0
        for e in evaluated
    ):
        transfer_in_transit_account = get_or_create_user_singleton_account(
            db,
            user_id=user.id,
            account_type=LedgerAccountType.TRANSFER_IN_TRANSIT,
            currency=salary_account.currency,
            name=f"Transfer In Transit ({salary_account.currency})",
        )

    for item in evaluated:
        allocation_id = uuid.uuid4()
        journal_entry_id: uuid.UUID | None = None

        if item.allocated_amount_minor > 0:
            if item.destination_type == SplitDestinationType.WALLET:
                assert item.wallet is not None
                post_res = post_transaction(
                    db,
                    idempotency_key=f"split:{execution_id}:alloc:{allocation_id}",
                    reference=f"SPL-W-{allocation_id.hex[:12].upper()}",
                    currency=salary_account.currency,
                    description=(
                        f"Split allocation to wallet '{item.destination_name}'"
                    ),
                    postings=[
                        PostingLine(
                            account_id=salary_account.ledger_account_id,
                            direction=PostingDirection.DEBIT,
                            amount_minor=item.allocated_amount_minor,
                        ),
                        PostingLine(
                            account_id=item.wallet.ledger_account_id,
                            direction=PostingDirection.CREDIT,
                            amount_minor=item.allocated_amount_minor,
                        ),
                    ],
                )
                journal_entry_id = post_res.entry.id
            else:
                assert transfer_in_transit_account is not None
                post_res = post_transaction(
                    db,
                    idempotency_key=f"split:{execution_id}:alloc:{allocation_id}",
                    reference=f"SPL-B-{allocation_id.hex[:12].upper()}",
                    currency=salary_account.currency,
                    description=(
                        f"Split reserve for beneficiary '{item.destination_name}'"
                    ),
                    postings=[
                        PostingLine(
                            account_id=salary_account.ledger_account_id,
                            direction=PostingDirection.DEBIT,
                            amount_minor=item.allocated_amount_minor,
                        ),
                        PostingLine(
                            account_id=transfer_in_transit_account.id,
                            direction=PostingDirection.CREDIT,
                            amount_minor=item.allocated_amount_minor,
                        ),
                    ],
                )
                journal_entry_id = post_res.entry.id

        alloc = SplitAllocation(
            id=allocation_id,
            split_execution_id=execution_id,
            split_rule_id=item.rule.id,
            destination_type=item.destination_type.value,
            wallet_id=item.wallet.id if item.wallet is not None else None,
            beneficiary_id=(
                item.beneficiary.id if item.beneficiary is not None else None
            ),
            rule_name_snapshot=item.rule.name,
            destination_name_snapshot=item.destination_name,
            priority_snapshot=item.rule.priority,
            allocation_method_snapshot=item.rule.method,
            allocation_value_snapshot=item.allocation_value,
            requested_amount_minor=item.requested_amount_minor,
            available_before_minor=item.available_before_minor,
            allocated_amount_minor=item.allocated_amount_minor,
            status=item.status.value,
            skip_or_fail_reason=item.skip_reason,
            journal_entry_id=journal_entry_id,
        )
        db.add(alloc)

    # Advance allocated_amount_minor on consumed inflows FIFO.
    to_consume = total_wallet + total_beneficiary
    for inflow in inflows_to_consume:
        if to_consume <= 0:
            break
        inflow_unallocated = inflow.amount_minor - inflow.allocated_amount_minor
        if inflow_unallocated <= 0:
            continue
        delta = min(inflow_unallocated, to_consume)
        inflow.allocated_amount_minor += delta
        to_consume -= delta

    log_audit(
        db,
        actor_type=actor_type,
        actor_id=user.id,
        action=f"split.{trigger_type.value}_executed",
        entity_type="split_execution",
        entity_id=execution_id,
        ip_address=ip_address,
        details={
            "reference": reference,
            "trigger_type": trigger_type.value,
            "salary_inflow_id": str(salary_inflow_id) if salary_inflow_id else None,
            "source_amount_minor": source_amount_minor,
            "total_wallet_allocated_minor": total_wallet,
            "total_beneficiary_allocated_minor": total_beneficiary,
            "remaining_amount_minor": remaining,
            "status": overall_status.value,
            "rule_count": len(evaluated),
        },
    )

    db.flush()
    return execution


def _load_execution_with_allocations(
    db: Session, execution_id: uuid.UUID
) -> SplitExecution:
    execution = db.scalar(
        select(SplitExecution)
        .options(selectinload(SplitExecution.allocations))
        .where(SplitExecution.id == execution_id)
    )
    assert execution is not None
    return execution


def preview_manual_split(db: Session, *, user: User) -> SplitPreviewResponse:
    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    currency = salary_account.currency if salary_account is not None else user.currency

    if (
        salary_account is None
        or salary_account.status != SalaryAccountStatus.ACTIVE.value
    ):
        return SplitPreviewResponse(
            can_execute=False,
            reason="No active salary collection account provisioned.",
            currency=currency,
            source_amount_minor=0,
            expected_wallet_allocated_minor=0,
            expected_beneficiary_allocated_minor=0,
            expected_remaining_minor=0,
            expected_status=None,
            items=[],
        )

    unallocated_inflows = db.scalars(
        select(SalaryInflow).where(
            SalaryInflow.user_id == user.id,
            SalaryInflow.allocated_amount_minor < SalaryInflow.amount_minor,
        )
    ).all()
    unallocated_total = sum(
        i.amount_minor - i.allocated_amount_minor for i in unallocated_inflows
    )
    salary_balance = get_account_balance(db, salary_account.ledger_account_id)
    source_amount_minor = min(unallocated_total, salary_balance)

    if source_amount_minor <= 0:
        return SplitPreviewResponse(
            can_execute=False,
            reason="No unallocated confirmed salary funds available.",
            currency=currency,
            source_amount_minor=0,
            expected_wallet_allocated_minor=0,
            expected_beneficiary_allocated_minor=0,
            expected_remaining_minor=0,
            expected_status=None,
            items=[],
        )

    rules, wallets, beneficiaries = _load_active_rules_and_destinations(db, user.id)
    if not rules:
        return SplitPreviewResponse(
            can_execute=False,
            reason="No active split rules configured.",
            currency=currency,
            source_amount_minor=source_amount_minor,
            expected_wallet_allocated_minor=0,
            expected_beneficiary_allocated_minor=0,
            expected_remaining_minor=source_amount_minor,
            expected_status=None,
            items=[],
        )

    evaluated, total_wallet, total_beneficiary, remaining, overall_status = (
        _evaluate_rules(
            db,
            user=user,
            source_amount_minor=source_amount_minor,
            rules=rules,
            wallets=wallets,
            beneficiaries=beneficiaries,
        )
    )
    return SplitPreviewResponse(
        can_execute=True,
        reason=None,
        currency=currency,
        source_amount_minor=source_amount_minor,
        expected_wallet_allocated_minor=total_wallet,
        expected_beneficiary_allocated_minor=total_beneficiary,
        expected_remaining_minor=remaining,
        expected_status=overall_status,
        items=[
            SplitPreviewItemResponse(
                split_rule_id=e.rule.id,
                destination_type=e.destination_type,
                wallet_id=e.wallet.id if e.wallet is not None else None,
                beneficiary_id=e.beneficiary.id if e.beneficiary is not None else None,
                rule_name=e.rule.name,
                destination_name=e.destination_name,
                priority=e.rule.priority,
                allocation_method=SplitRuleMethod(e.rule.method),
                allocation_value=e.allocation_value,
                requested_amount_minor=e.requested_amount_minor,
                available_before_minor=e.available_before_minor,
                expected_allocated_minor=e.allocated_amount_minor,
                expected_status=e.status,
                skip_reason=e.skip_reason,
            )
            for e in evaluated
        ],
    )


def execute_manual_split(
    db: Session,
    *,
    user: User,
    idempotency_key: str,
    ip_address: str | None = None,
) -> SplitExecution:
    cleaned_key = idempotency_key.strip()
    if not cleaned_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required and cannot be blank.",
        )

    scoped_key = f"manual:{user.id}:{cleaned_key}"[:128]
    existing = db.scalar(
        select(SplitExecution)
        .options(selectinload(SplitExecution.allocations))
        .where(SplitExecution.idempotency_key == scoped_key)
    )
    if existing is not None:
        return existing

    # Lock salary_account row FOR UPDATE to serialize concurrent manual/auto runs.
    salary_account = db.scalar(
        select(SalaryAccount)
        .where(SalaryAccount.user_id == user.id)
        .with_for_update()
    )
    if (
        salary_account is None
        or salary_account.status != SalaryAccountStatus.ACTIVE.value
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active salary collection account is required to run a split.",
        )

    # Re-check idempotency under lock in case a concurrent request just committed.
    existing = db.scalar(
        select(SplitExecution)
        .options(selectinload(SplitExecution.allocations))
        .where(SplitExecution.idempotency_key == scoped_key)
    )
    if existing is not None:
        return existing

    inflows = list(
        db.scalars(
            select(SalaryInflow)
            .where(
                SalaryInflow.user_id == user.id,
                SalaryInflow.allocated_amount_minor < SalaryInflow.amount_minor,
            )
            .order_by(SalaryInflow.confirmed_at.asc(), SalaryInflow.id.asc())
            .with_for_update()
        ).all()
    )
    unallocated_total = sum(i.amount_minor - i.allocated_amount_minor for i in inflows)
    salary_balance = get_account_balance(db, salary_account.ledger_account_id)
    source_amount_minor = min(unallocated_total, salary_balance)

    if source_amount_minor <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No unallocated confirmed salary funds available to split.",
        )

    rules, wallets, beneficiaries = _load_active_rules_and_destinations(db, user.id)
    if not rules:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active split rules configured.",
        )

    evaluated, total_wallet, total_beneficiary, remaining, overall_status = (
        _evaluate_rules(
            db,
            user=user,
            source_amount_minor=source_amount_minor,
            rules=rules,
            wallets=wallets,
            beneficiaries=beneficiaries,
        )
    )

    pay_cycle = (
        inflows[-1].pay_cycle if inflows else _current_pay_cycle(user.timezone)
    )
    linked_inflow_id = inflows[0].id if len(inflows) == 1 else None

    try:
        execution = _persist_split_execution(
            db,
            user=user,
            salary_account=salary_account,
            inflows_to_consume=inflows,
            salary_inflow_id=linked_inflow_id,
            pay_cycle=pay_cycle,
            trigger_type=SplitTriggerType.MANUAL,
            idempotency_key=scoped_key,
            source_amount_minor=source_amount_minor,
            evaluated=evaluated,
            total_wallet=total_wallet,
            total_beneficiary=total_beneficiary,
            remaining=remaining,
            overall_status=overall_status,
            actor_type=AuditActorType.CUSTOMER,
            ip_address=ip_address,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raced = db.scalar(
            select(SplitExecution)
            .options(selectinload(SplitExecution.allocations))
            .where(SplitExecution.idempotency_key == scoped_key)
        )
        if raced is not None:
            return raced
        raise

    return _load_execution_with_allocations(db, execution.id)


def execute_auto_split_for_inflow(
    db: Session,
    *,
    inflow_id: uuid.UUID,
    ip_address: str | None = None,
) -> SplitExecution | None:
    # Lock salary_inflow and salary_account FOR UPDATE so auto and manual runs
    # cannot overlap on the same funds.
    inflow = db.scalar(
        select(SalaryInflow).where(SalaryInflow.id == inflow_id).with_for_update()
    )
    if inflow is None:
        return None

    salary_account = db.scalar(
        select(SalaryAccount)
        .where(SalaryAccount.id == inflow.salary_account_id)
        .with_for_update()
    )
    if (
        salary_account is None
        or salary_account.status != SalaryAccountStatus.ACTIVE.value
    ):
        return None

    existing = db.scalar(
        select(SplitExecution)
        .options(selectinload(SplitExecution.allocations))
        .where(
            SplitExecution.salary_inflow_id == inflow.id,
            SplitExecution.trigger_type == SplitTriggerType.AUTOMATIC.value,
        )
    )
    if existing is not None:
        return existing

    user = db.get(User, inflow.user_id)
    if user is None or user.kyc_status != KycStatus.APPROVED.value:
        return None

    unallocated = inflow.amount_minor - inflow.allocated_amount_minor
    salary_balance = get_account_balance(db, salary_account.ledger_account_id)
    source_amount_minor = min(unallocated, salary_balance)
    if source_amount_minor <= 0:
        return None

    rules, wallets, beneficiaries = _load_active_rules_and_destinations(db, user.id)
    if not rules:
        return None

    evaluated, total_wallet, total_beneficiary, remaining, overall_status = (
        _evaluate_rules(
            db,
            user=user,
            source_amount_minor=source_amount_minor,
            rules=rules,
            wallets=wallets,
            beneficiaries=beneficiaries,
        )
    )

    scoped_key = f"auto:inflow:{inflow.id}"
    try:
        execution = _persist_split_execution(
            db,
            user=user,
            salary_account=salary_account,
            inflows_to_consume=[inflow],
            salary_inflow_id=inflow.id,
            pay_cycle=inflow.pay_cycle,
            trigger_type=SplitTriggerType.AUTOMATIC,
            idempotency_key=scoped_key,
            source_amount_minor=source_amount_minor,
            evaluated=evaluated,
            total_wallet=total_wallet,
            total_beneficiary=total_beneficiary,
            remaining=remaining,
            overall_status=overall_status,
            actor_type=AuditActorType.SYSTEM,
            ip_address=ip_address,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.scalar(
            select(SplitExecution)
            .options(selectinload(SplitExecution.allocations))
            .where(
                SplitExecution.salary_inflow_id == inflow.id,
                SplitExecution.trigger_type == SplitTriggerType.AUTOMATIC.value,
            )
        )

    return _load_execution_with_allocations(db, execution.id)


def list_split_executions(
    db: Session,
    *,
    user: User,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[SplitExecution], int]:
    total = db.scalar(
        select(func.count())
        .select_from(SplitExecution)
        .where(SplitExecution.user_id == user.id)
    )
    items = list(
        db.scalars(
            select(SplitExecution)
            .where(SplitExecution.user_id == user.id)
            .order_by(SplitExecution.created_at.desc(), SplitExecution.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    )
    return items, int(total or 0)


def get_split_execution(
    db: Session,
    *,
    user: User,
    execution_id: uuid.UUID,
) -> SplitExecution:
    execution = db.scalar(
        select(SplitExecution)
        .options(selectinload(SplitExecution.allocations))
        .where(
            SplitExecution.id == execution_id,
            SplitExecution.user_id == user.id,
        )
    )
    if execution is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Split execution not found.",
        )
    return execution
