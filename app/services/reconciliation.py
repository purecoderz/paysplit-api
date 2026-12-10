"""Vendor-agnostic transfer reconciliation & reconcile-before-retry service."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import uuid

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit_log import AuditActorType
from app.models.outbound_transfer import (
    FINALIZED_TRANSFER_STATUSES,
    OutboundTransfer,
    OutboundTransferStatus,
)
from app.ports.payments import PaymentProvider, PaymentProviderError, TransferStatus
from app.services.transfers import (
    _schedule_transfer_retry,
    reverse_outbound_transfer,
    send_transfer_to_provider,
    settle_outbound_transfer,
)


@dataclass(slots=True)
class ReconciliationSummary:
    checked: int = 0
    settled: int = 0
    retried: int = 0
    reversed: int = 0
    still_pending: int = 0
    errors: int = 0


def reconcile_single_transfer(
    db: Session,
    *,
    transfer_id: uuid.UUID,
    payment_provider: PaymentProvider,
    now: datetime | None = None,
) -> str:
    """Reconcile a single non-finalized transfer against the payment provider.

    Protocol (Reconcile-Before-Retry):
    1. Always query `payment_provider.get_transfer_status(idempotency_key)` first.
    2. If `success` -> finalize settlement ledger (`transfer_in_transit -> outbound_settlement`).
    3. If `pending` -> keep pending/retrying and push `next_retry_at` forward.
    4. Only if `not_found` or `failed`/`reversed`:
       - If `not_found` and `retry_count < TRANSFER_MAX_RETRIES`: safely re-send via `initiate_transfer`.
       - If `failed` and `retry_count < TRANSFER_MAX_RETRIES`: safely re-send if not reversed, or reverse once retries exhausted.
       - Once retries are exhausted (or `reversed`): post compensating reversal (`transfer_in_transit -> user_salary`).
    """
    current_time = now or datetime.now(UTC)
    transfer = db.get(OutboundTransfer, transfer_id)
    if transfer is None or transfer.status in FINALIZED_TRANSFER_STATUSES:
        return "noop"

    try:
        provider_status = payment_provider.get_transfer_status(
            idempotency_key=transfer.idempotency_key
        )
    except PaymentProviderError as exc:
        if exc.retryable and transfer.retry_count < settings.TRANSFER_MAX_RETRIES:
            _schedule_transfer_retry(
                db,
                transfer=transfer,
                failure_reason=f"Reconciliation status check failed: {exc}",
                now=current_time,
            )
            db.commit()
            return "error"
        return "error"

    if provider_status.status == TransferStatus.SUCCESS:
        settle_outbound_transfer(
            db,
            transfer_id=transfer.id,
            provider_transfer_code=provider_status.provider_transfer_code,
            provider_reference=provider_status.provider_reference,
            actor_type=AuditActorType.SYSTEM,
        )
        db.commit()
        return "settled"

    if provider_status.status == TransferStatus.PENDING:
        transfer.next_retry_at = current_time + timedelta(
            seconds=settings.TRANSFER_RETRY_BASE_SECONDS
        )
        if provider_status.provider_transfer_code:
            transfer.provider_transfer_code = provider_status.provider_transfer_code
        db.commit()
        return "still_pending"

    if provider_status.status == TransferStatus.REVERSED:
        reverse_outbound_transfer(
            db,
            transfer_id=transfer.id,
            failure_reason=provider_status.failure_reason
            or "Transfer reversed at provider.",
            provider_transfer_code=provider_status.provider_transfer_code,
            provider_reference=provider_status.provider_reference,
            actor_type=AuditActorType.SYSTEM,
        )
        db.commit()
        return "reversed"

    # Provider confirmed `not_found` or `failed`.
    if transfer.retry_count < settings.TRANSFER_MAX_RETRIES:
        transfer.retry_count += 1
        db.commit()
        updated = send_transfer_to_provider(
            db,
            transfer_id=transfer.id,
            payment_provider=payment_provider,
        )
        if updated.status == OutboundTransferStatus.SUCCESS.value:
            return "settled"
        if updated.status == OutboundTransferStatus.REVERSED.value:
            return "reversed"
        return "retried"

    reverse_outbound_transfer(
        db,
        transfer_id=transfer.id,
        failure_reason=provider_status.failure_reason
        or "Transfer failed after max retries.",
        provider_transfer_code=provider_status.provider_transfer_code,
        provider_reference=provider_status.provider_reference,
        actor_type=AuditActorType.SYSTEM,
    )
    db.commit()
    return "reversed"


def reconcile_pending_transfers(
    db: Session,
    *,
    payment_provider: PaymentProvider,
    now: datetime | None = None,
    limit: int = 50,
) -> ReconciliationSummary:
    """Reconcile due `retrying` transfers and stale `pending` transfers."""
    current_time = now or datetime.now(UTC)
    stale_cutoff = current_time - timedelta(
        seconds=settings.TRANSFER_STALE_PENDING_SECONDS
    )

    due_ids = list(
        db.scalars(
            select(OutboundTransfer.id)
            .where(
                OutboundTransfer.provider == payment_provider.provider_name,
                or_(
                    and_(
                        OutboundTransfer.status == OutboundTransferStatus.RETRYING.value,
                        or_(
                            OutboundTransfer.next_retry_at.is_(None),
                            OutboundTransfer.next_retry_at <= current_time,
                        ),
                    ),
                    and_(
                        OutboundTransfer.status == OutboundTransferStatus.PENDING.value,
                        OutboundTransfer.updated_at <= stale_cutoff,
                    ),
                ),
            )
            .order_by(OutboundTransfer.created_at.asc())
            .limit(limit)
        ).all()
    )

    summary = ReconciliationSummary()
    for transfer_id in due_ids:
        summary.checked += 1
        outcome = reconcile_single_transfer(
            db,
            transfer_id=transfer_id,
            payment_provider=payment_provider,
            now=current_time,
        )
        if outcome == "settled":
            summary.settled += 1
        elif outcome == "retried":
            summary.retried += 1
        elif outcome == "reversed":
            summary.reversed += 1
        elif outcome == "still_pending":
            summary.still_pending += 1
        elif outcome == "error":
            summary.errors += 1

    return summary
