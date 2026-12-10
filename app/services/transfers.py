from datetime import UTC, datetime, timedelta
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit_log import AuditActorType
from app.models.beneficiary import Beneficiary
from app.models.ledger import LedgerAccountType, PostingDirection
from app.models.outbound_transfer import (
    FINALIZED_TRANSFER_STATUSES,
    LIMIT_COUNTED_TRANSFER_STATUSES,
    OutboundTransfer,
    OutboundTransferStatus,
    build_transfer_idempotency_key,
)
from app.models.salary_account import SalaryAccount
from app.models.split_execution import (
    SplitAllocation,
    SplitAllocationStatus,
    SplitDestinationType,
    SplitExecution,
    SplitExecutionStatus,
)
from app.ports.payments import (
    NormalizedWebhookEvent,
    PaymentProvider,
    PaymentProviderError,
    TransferStatus,
    WebhookEventKind,
)
from app.services.audit import log_audit
from app.services.ledger import (
    PostingLine,
    get_or_create_system_account,
    get_or_create_user_singleton_account,
    post_transaction,
)


def _resolve_timezone(user_timezone: str | None) -> ZoneInfo:
    tz_name = (user_timezone or "Africa/Lagos").strip() or "Africa/Lagos"
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Africa/Lagos")


def get_user_disbursement_usage_minor(
    db: Session,
    *,
    user_id: uuid.UUID,
    user_timezone: str | None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Return (daily_used_minor, monthly_used_minor) in the user's local timezone.

    Counts outbound transfers with status in ('pending', 'retrying', 'success').
    """
    current_utc = now or datetime.now(UTC)
    tz = _resolve_timezone(user_timezone)
    local_now = current_utc.astimezone(tz)

    day_start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start_local = day_start_local.replace(day=1)

    day_start_utc = day_start_local.astimezone(UTC)
    month_start_utc = month_start_local.astimezone(UTC)

    daily_used = db.scalar(
        select(func.coalesce(func.sum(OutboundTransfer.amount_minor), 0)).where(
            OutboundTransfer.user_id == user_id,
            OutboundTransfer.status.in_(LIMIT_COUNTED_TRANSFER_STATUSES),
            OutboundTransfer.created_at >= day_start_utc,
        )
    )
    monthly_used = db.scalar(
        select(func.coalesce(func.sum(OutboundTransfer.amount_minor), 0)).where(
            OutboundTransfer.user_id == user_id,
            OutboundTransfer.status.in_(LIMIT_COUNTED_TRANSFER_STATUSES),
            OutboundTransfer.created_at >= month_start_utc,
        )
    )
    return int(daily_used or 0), int(monthly_used or 0)


def _compute_overall_execution_status(statuses: list[str]) -> SplitExecutionStatus:
    if not statuses:
        return SplitExecutionStatus.FAILED
    if any(
        s in (SplitAllocationStatus.PENDING.value, SplitAllocationStatus.RETRYING.value)
        for s in statuses
    ):
        return SplitExecutionStatus.PENDING
    success_count = sum(1 for s in statuses if s == SplitAllocationStatus.SUCCESS.value)
    if success_count == len(statuses):
        return SplitExecutionStatus.SUCCESSFUL
    if success_count > 0:
        return SplitExecutionStatus.PARTIALLY_COMPLETED
    return SplitExecutionStatus.FAILED


def _recompute_execution_after_allocation_update(
    db: Session,
    *,
    execution_id: uuid.UUID,
    reversed_amount_minor: int = 0,
    now: datetime,
) -> SplitExecution | None:
    execution = db.scalar(
        select(SplitExecution)
        .where(SplitExecution.id == execution_id)
        .with_for_update()
    )
    if execution is None:
        return None

    if reversed_amount_minor > 0:
        # Adjust both columns together so ck_split_executions_totals_balance holds.
        execution.total_beneficiary_allocated_minor -= reversed_amount_minor
        execution.remaining_amount_minor += reversed_amount_minor

    all_statuses = list(
        db.scalars(
            select(SplitAllocation.status).where(
                SplitAllocation.split_execution_id == execution.id
            )
        ).all()
    )
    new_status = _compute_overall_execution_status(all_statuses)
    execution.status = new_status.value
    if new_status != SplitExecutionStatus.PENDING and execution.completed_at is None:
        execution.completed_at = now
    db.flush()
    return execution


def settle_outbound_transfer(
    db: Session,
    *,
    transfer_id: uuid.UUID,
    provider_transfer_code: str | None = None,
    provider_reference: str | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    ip_address: str | None = None,
) -> OutboundTransfer:
    transfer = db.scalar(
        select(OutboundTransfer)
        .where(OutboundTransfer.id == transfer_id)
        .with_for_update()
    )
    if transfer is None:
        raise ValueError(f"OutboundTransfer {transfer_id} not found.")

    if transfer.status in FINALIZED_TRANSFER_STATUSES:
        return transfer

    now = datetime.now(UTC)
    in_transit_account = get_or_create_user_singleton_account(
        db,
        user_id=transfer.user_id,
        account_type=LedgerAccountType.TRANSFER_IN_TRANSIT,
        currency=transfer.currency,
        name=f"Transfer In-Transit ({transfer.currency})",
    )
    settlement_account = get_or_create_system_account(
        db,
        account_type=LedgerAccountType.OUTBOUND_SETTLEMENT,
        currency=transfer.currency,
        name=f"Outbound Settlement ({transfer.currency})",
    )

    post_result = post_transaction(
        db,
        idempotency_key=f"transfer-settle:{transfer.id}",
        reference=f"TRF-SETTLE-{transfer.idempotency_key}",
        currency=transfer.currency,
        description=f"Beneficiary transfer settlement ({transfer.idempotency_key})",
        postings=[
            PostingLine(
                account_id=in_transit_account.id,
                direction=PostingDirection.DEBIT,
                amount_minor=transfer.amount_minor,
            ),
            PostingLine(
                account_id=settlement_account.id,
                direction=PostingDirection.CREDIT,
                amount_minor=transfer.amount_minor,
            ),
        ],
    )

    transfer.status = OutboundTransferStatus.SUCCESS.value
    transfer.settlement_journal_entry_id = post_result.entry.id
    transfer.settled_at = now
    transfer.next_retry_at = None
    transfer.failure_reason = None
    if provider_transfer_code:
        transfer.provider_transfer_code = provider_transfer_code
    if provider_reference:
        transfer.provider_reference = provider_reference

    allocation = db.scalar(
        select(SplitAllocation)
        .where(SplitAllocation.id == transfer.split_allocation_id)
        .with_for_update()
    )
    if allocation is not None:
        allocation.status = SplitAllocationStatus.SUCCESS.value
        allocation.skip_or_fail_reason = None

    db.flush()
    _recompute_execution_after_allocation_update(
        db, execution_id=transfer.split_execution_id, reversed_amount_minor=0, now=now
    )

    log_audit(
        db,
        action="transfer.settled",
        actor_type=actor_type,
        actor_id=transfer.user_id,
        entity_type="outbound_transfer",
        entity_id=transfer.id,
        ip_address=ip_address,
        details={
            "idempotency_key": transfer.idempotency_key,
            "provider": transfer.provider,
            "amount_minor": transfer.amount_minor,
            "currency": transfer.currency,
            "settlement_journal_entry_id": str(post_result.entry.id),
        },
    )
    return transfer


def reverse_outbound_transfer(
    db: Session,
    *,
    transfer_id: uuid.UUID,
    failure_reason: str,
    provider_transfer_code: str | None = None,
    provider_reference: str | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    ip_address: str | None = None,
) -> OutboundTransfer:
    transfer = db.scalar(
        select(OutboundTransfer)
        .where(OutboundTransfer.id == transfer_id)
        .with_for_update()
    )
    if transfer is None:
        raise ValueError(f"OutboundTransfer {transfer_id} not found.")

    if transfer.status in FINALIZED_TRANSFER_STATUSES:
        return transfer

    now = datetime.now(UTC)
    in_transit_account = get_or_create_user_singleton_account(
        db,
        user_id=transfer.user_id,
        account_type=LedgerAccountType.TRANSFER_IN_TRANSIT,
        currency=transfer.currency,
        name=f"Transfer In-Transit ({transfer.currency})",
    )
    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == transfer.user_id)
    )
    if salary_account is None:
        raise ValueError(f"SalaryAccount not found for user {transfer.user_id}.")

    post_result = post_transaction(
        db,
        idempotency_key=f"transfer-reverse:{transfer.id}",
        reference=f"TRF-REV-{transfer.idempotency_key}",
        currency=transfer.currency,
        description=f"Compensating reversal for failed transfer ({transfer.idempotency_key})",
        reverses_journal_entry_id=transfer.reservation_journal_entry_id,
        postings=[
            PostingLine(
                account_id=in_transit_account.id,
                direction=PostingDirection.DEBIT,
                amount_minor=transfer.amount_minor,
            ),
            PostingLine(
                account_id=salary_account.ledger_account_id,
                direction=PostingDirection.CREDIT,
                amount_minor=transfer.amount_minor,
            ),
        ],
    )

    clean_reason = (failure_reason or "transfer_failed").strip()[:255]
    transfer.status = OutboundTransferStatus.REVERSED.value
    transfer.reversal_journal_entry_id = post_result.entry.id
    transfer.reversed_at = now
    transfer.next_retry_at = None
    transfer.failure_reason = clean_reason
    if provider_transfer_code:
        transfer.provider_transfer_code = provider_transfer_code
    if provider_reference:
        transfer.provider_reference = provider_reference

    allocation = db.scalar(
        select(SplitAllocation)
        .where(SplitAllocation.id == transfer.split_allocation_id)
        .with_for_update()
    )
    if allocation is not None:
        allocation.status = SplitAllocationStatus.FAILED.value
        allocation.skip_or_fail_reason = clean_reason[:128]

    db.flush()
    _recompute_execution_after_allocation_update(
        db,
        execution_id=transfer.split_execution_id,
        reversed_amount_minor=transfer.amount_minor,
        now=now,
    )

    log_audit(
        db,
        action="transfer.reversed",
        actor_type=actor_type,
        actor_id=transfer.user_id,
        entity_type="outbound_transfer",
        entity_id=transfer.id,
        ip_address=ip_address,
        details={
            "idempotency_key": transfer.idempotency_key,
            "provider": transfer.provider,
            "amount_minor": transfer.amount_minor,
            "currency": transfer.currency,
            "failure_reason": clean_reason,
            "reversal_journal_entry_id": str(post_result.entry.id),
        },
    )
    return transfer


def _schedule_transfer_retry(
    db: Session,
    *,
    transfer: OutboundTransfer,
    failure_reason: str,
    now: datetime,
    ip_address: str | None = None,
) -> OutboundTransfer:
    transfer.retry_count += 1
    backoff_seconds = settings.TRANSFER_RETRY_BASE_SECONDS * (
        2 ** (transfer.retry_count - 1)
    )
    transfer.status = OutboundTransferStatus.RETRYING.value
    transfer.next_retry_at = now + timedelta(seconds=backoff_seconds)
    transfer.failure_reason = (failure_reason or "transient_provider_error").strip()[:255]

    allocation = db.scalar(
        select(SplitAllocation)
        .where(SplitAllocation.id == transfer.split_allocation_id)
        .with_for_update()
    )
    if allocation is not None and allocation.status != SplitAllocationStatus.SUCCESS.value:
        allocation.status = SplitAllocationStatus.RETRYING.value
        allocation.skip_or_fail_reason = transfer.failure_reason[:128]

    log_audit(
        db,
        action="transfer.retry_scheduled",
        actor_type=AuditActorType.SYSTEM,
        actor_id=transfer.user_id,
        entity_type="outbound_transfer",
        entity_id=transfer.id,
        ip_address=ip_address,
        details={
            "idempotency_key": transfer.idempotency_key,
            "retry_count": transfer.retry_count,
            "next_retry_at": transfer.next_retry_at.isoformat(),
            "failure_reason": transfer.failure_reason,
        },
    )
    return transfer


def _get_or_create_transfer_record(
    db: Session,
    *,
    execution: SplitExecution,
    allocation: SplitAllocation,
    provider_name: str,
) -> tuple[OutboundTransfer, bool]:
    idempotency_key = build_transfer_idempotency_key(allocation.id)
    existing = db.scalar(
        select(OutboundTransfer).where(
            OutboundTransfer.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        return existing, False

    assert allocation.beneficiary_id is not None
    assert allocation.journal_entry_id is not None

    transfer = OutboundTransfer(
        user_id=execution.user_id,
        split_execution_id=execution.id,
        split_allocation_id=allocation.id,
        beneficiary_id=allocation.beneficiary_id,
        idempotency_key=idempotency_key,
        provider=provider_name,
        amount_minor=allocation.allocated_amount_minor,
        currency=execution.currency,
        status=OutboundTransferStatus.PENDING.value,
        reservation_journal_entry_id=allocation.journal_entry_id,
    )
    try:
        with db.begin_nested():
            db.add(transfer)
            db.flush()
        return transfer, True
    except IntegrityError:
        existing = db.scalar(
            select(OutboundTransfer).where(
                OutboundTransfer.idempotency_key == idempotency_key
            )
        )
        assert existing is not None
        return existing, False


def _ensure_recipient_code(
    db: Session,
    *,
    beneficiary: Beneficiary,
    payment_provider: PaymentProvider,
) -> str:
    if beneficiary.provider_recipient_code:
        return beneficiary.provider_recipient_code

    recipient = payment_provider.create_transfer_recipient(
        name=beneficiary.account_name or beneficiary.name,
        bank_code=beneficiary.bank_code,
        account_number=beneficiary.account_number,
        currency=beneficiary.currency,
    )
    beneficiary.provider_recipient_code = recipient.recipient_code
    db.flush()
    return recipient.recipient_code


def send_transfer_to_provider(
    db: Session,
    *,
    transfer_id: uuid.UUID,
    payment_provider: PaymentProvider,
    ip_address: str | None = None,
) -> OutboundTransfer:
    transfer = db.get(OutboundTransfer, transfer_id)
    if transfer is None:
        raise ValueError(f"OutboundTransfer {transfer_id} not found.")
    if transfer.status in FINALIZED_TRANSFER_STATUSES:
        return transfer

    beneficiary = db.get(Beneficiary, transfer.beneficiary_id)
    if beneficiary is None:
        reverse_outbound_transfer(
            db,
            transfer_id=transfer.id,
            failure_reason="Beneficiary record not found.",
            ip_address=ip_address,
        )
        db.commit()
        db.refresh(transfer)
        return transfer

    now = datetime.now(UTC)
    try:
        recipient_code = _ensure_recipient_code(
            db, beneficiary=beneficiary, payment_provider=payment_provider
        )
        transfer.provider_recipient_code = recipient_code
        db.commit()

        result = payment_provider.initiate_transfer(
            recipient_code=recipient_code,
            amount_minor=transfer.amount_minor,
            currency=transfer.currency,
            idempotency_key=transfer.idempotency_key,
            reason=beneficiary.narration or f"PaySplit transfer to {beneficiary.name}",
        )
    except PaymentProviderError as exc:
        if exc.retryable:
            if transfer.retry_count < settings.TRANSFER_MAX_RETRIES:
                _schedule_transfer_retry(
                    db,
                    transfer=transfer,
                    failure_reason=str(exc),
                    now=now,
                    ip_address=ip_address,
                )
            else:
                reverse_outbound_transfer(
                    db,
                    transfer_id=transfer.id,
                    failure_reason=f"Max retries exhausted: {exc}",
                    ip_address=ip_address,
                )
        else:
            reverse_outbound_transfer(
                db,
                transfer_id=transfer.id,
                failure_reason=str(exc),
                ip_address=ip_address,
            )
        db.commit()
        db.refresh(transfer)
        return transfer

    if result.status == TransferStatus.SUCCESS:
        settle_outbound_transfer(
            db,
            transfer_id=transfer.id,
            provider_transfer_code=result.provider_transfer_code,
            provider_reference=result.provider_reference,
            ip_address=ip_address,
        )
    elif result.status in (TransferStatus.FAILED, TransferStatus.REVERSED):
        reverse_outbound_transfer(
            db,
            transfer_id=transfer.id,
            failure_reason=result.failure_reason or "Provider rejected transfer.",
            provider_transfer_code=result.provider_transfer_code,
            provider_reference=result.provider_reference,
            ip_address=ip_address,
        )
    else:
        transfer.status = OutboundTransferStatus.PENDING.value
        transfer.provider_transfer_code = result.provider_transfer_code
        transfer.provider_reference = result.provider_reference or transfer.idempotency_key
        transfer.next_retry_at = None
        transfer.failure_reason = None
        log_audit(
            db,
            action="transfer.initiated",
            actor_type=AuditActorType.SYSTEM,
            actor_id=transfer.user_id,
            entity_type="outbound_transfer",
            entity_id=transfer.id,
            ip_address=ip_address,
            details={
                "idempotency_key": transfer.idempotency_key,
                "provider": transfer.provider,
                "provider_transfer_code": transfer.provider_transfer_code,
                "amount_minor": transfer.amount_minor,
                "currency": transfer.currency,
            },
        )

    db.commit()
    db.refresh(transfer)
    return transfer


def dispatch_pending_transfers_for_execution(
    db: Session,
    *,
    execution_id: uuid.UUID,
    payment_provider: PaymentProvider,
    ip_address: str | None = None,
) -> list[OutboundTransfer]:
    execution = db.get(SplitExecution, execution_id)
    if execution is None:
        return []

    allocations = list(
        db.scalars(
            select(SplitAllocation)
            .where(
                SplitAllocation.split_execution_id == execution.id,
                SplitAllocation.destination_type == SplitDestinationType.BENEFICIARY.value,
                SplitAllocation.status == SplitAllocationStatus.PENDING.value,
                SplitAllocation.journal_entry_id.is_not(None),
            )
            .order_by(SplitAllocation.priority_snapshot.asc(), SplitAllocation.created_at.asc())
        ).all()
    )
    if not allocations:
        return []

    transfers: list[OutboundTransfer] = []
    for allocation in allocations:
        transfer, created = _get_or_create_transfer_record(
            db,
            execution=execution,
            allocation=allocation,
            provider_name=payment_provider.provider_name,
        )
        # Commit the idempotency record before making any external network call.
        db.commit()
        if not created and (
            transfer.status in FINALIZED_TRANSFER_STATUSES
            or transfer.provider_transfer_code is not None
        ):
            transfers.append(transfer)
            continue

        updated = send_transfer_to_provider(
            db,
            transfer_id=transfer.id,
            payment_provider=payment_provider,
            ip_address=ip_address,
        )
        transfers.append(updated)

    return transfers


def handle_transfer_webhook(
    db: Session,
    *,
    event: NormalizedWebhookEvent,
    ip_address: str | None = None,
) -> tuple[str, OutboundTransfer | None]:
    if not event.provider_reference:
        return "ignored", None

    transfer = db.scalar(
        select(OutboundTransfer).where(
            OutboundTransfer.provider == event.provider,
            (OutboundTransfer.idempotency_key == event.provider_reference)
            | (OutboundTransfer.provider_reference == event.provider_reference),
        )
    )
    if transfer is None:
        return "ignored", None

    if transfer.status in FINALIZED_TRANSFER_STATUSES:
        return "duplicate", transfer

    if event.kind == WebhookEventKind.TRANSFER_SUCCESS:
        settle_outbound_transfer(
            db,
            transfer_id=transfer.id,
            provider_transfer_code=event.transfer_code,
            provider_reference=event.provider_reference,
            actor_type=AuditActorType.WEBHOOK,
            ip_address=ip_address,
        )
        return "processed", transfer

    if event.kind in (
        WebhookEventKind.TRANSFER_FAILED,
        WebhookEventKind.TRANSFER_REVERSED,
    ):
        reason = event.failure_reason or (
            "Transfer reversed by provider."
            if event.kind == WebhookEventKind.TRANSFER_REVERSED
            else "Transfer failed at provider."
        )
        reverse_outbound_transfer(
            db,
            transfer_id=transfer.id,
            failure_reason=reason,
            provider_transfer_code=event.transfer_code,
            provider_reference=event.provider_reference,
            actor_type=AuditActorType.WEBHOOK,
            ip_address=ip_address,
        )
        return "processed", transfer

    return "ignored", transfer
