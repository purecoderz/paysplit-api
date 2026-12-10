from collections.abc import Mapping
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditActorType
from app.models.beneficiary import Beneficiary
from app.models.ledger import LedgerAccountType, PostingDirection
from app.models.salary_account import SalaryAccount, SalaryAccountStatus
from app.models.salary_inflow import SalaryInflow, SalaryInflowStatus
from app.models.user import User
from app.models.webhook_event import WebhookEvent, WebhookProcessedStatus
from app.ports.payments import (
    PaymentProvider,
    WebhookEventKind,
    WebhookPayloadError,
    WebhookSignatureError,
)
from app.schemas.salary_account import WebhookAckResponse
from app.services.audit import log_audit
from app.services.ledger import (
    PostingLine,
    get_or_create_system_account,
    post_transaction,
)
from app.services.notifications import (
    notify_disbursement_receipt,
    notify_salary_received,
    notify_transfer_failed,
)
from app.services.split_engine import execute_auto_split_for_inflow
from app.services.transfers import (
    dispatch_pending_transfers_for_execution,
    handle_transfer_webhook,
)


def _compute_pay_cycle(confirmed_at: datetime, user_timezone: str | None) -> str:
    tz_name = (user_timezone or "Africa/Lagos").strip() or "Africa/Lagos"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("Africa/Lagos")
    local_dt = confirmed_at.astimezone(tz)
    return local_dt.strftime("%Y-%m")


def process_payment_webhook(
    db: Session,
    *,
    provider_name: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    payment_provider: PaymentProvider,
    ip_address: str | None = None,
    is_admin_test: bool = False,
) -> WebhookAckResponse:
    normalized_provider = provider_name.strip().lower()
    if normalized_provider != payment_provider.provider_name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unsupported payment webhook provider '{normalized_provider}'.",
        )

    try:
        event = payment_provider.verify_and_parse_webhook(
            headers=headers, raw_body=raw_body
        )
    except WebhookSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    except WebhookPayloadError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    webhook_row = WebhookEvent(
        provider=event.provider,
        provider_event_id=event.provider_event_id,
        event_type=event.event_type,
        signature_valid=True,
        payload=event.raw_payload,
        processed_status=WebhookProcessedStatus.RECEIVED.value,
    )
    try:
        with db.begin_nested():
            db.add(webhook_row)
            db.flush()
    except IntegrityError:
        return WebhookAckResponse(
            status="duplicate", event_id=event.provider_event_id
        )

    now = datetime.now(UTC)

    if event.kind in (
        WebhookEventKind.TRANSFER_SUCCESS,
        WebhookEventKind.TRANSFER_FAILED,
        WebhookEventKind.TRANSFER_REVERSED,
    ):
        outcome, transfer = handle_transfer_webhook(
            db, event=event, ip_address=ip_address
        )
        webhook_row.processed_status = (
            WebhookProcessedStatus.IGNORED.value
            if outcome == "ignored"
            else WebhookProcessedStatus.PROCESSED.value
        )
        webhook_row.processed_at = now
        db.commit()

        if outcome == "processed" and transfer is not None:
            tr_user = db.get(User, transfer.user_id)
            tr_ben = db.get(Beneficiary, transfer.beneficiary_id)
            if tr_user is not None:
                iso_factory = sessionmaker(
                    bind=db.get_bind(), autocommit=False, autoflush=False
                )
                ben_name = tr_ben.name if tr_ben is not None else "Beneficiary"
                acct_masked = (
                    tr_ben.account_number_masked if tr_ben is not None else "******"
                )
                if event.kind == WebhookEventKind.TRANSFER_SUCCESS:
                    notify_disbursement_receipt(
                        user_id=tr_user.id,
                        recipient_email=tr_user.email,
                        first_name=tr_user.first_name,
                        transfer_id=transfer.id,
                        amount_minor=transfer.amount_minor,
                        currency=transfer.currency,
                        beneficiary_name=ben_name,
                        account_number_masked=acct_masked,
                        reference=transfer.provider_reference or transfer.idempotency_key,
                        session_factory=iso_factory,
                    )
                else:
                    notify_transfer_failed(
                        user_id=tr_user.id,
                        recipient_email=tr_user.email,
                        first_name=tr_user.first_name,
                        transfer_id=transfer.id,
                        amount_minor=transfer.amount_minor,
                        currency=transfer.currency,
                        beneficiary_name=ben_name,
                        account_number_masked=acct_masked,
                        failure_reason=transfer.failure_reason,
                        session_factory=iso_factory,
                    )

        return WebhookAckResponse(
            status=outcome, event_id=event.provider_event_id
        )

    if event.kind != WebhookEventKind.PAY_IN_CONFIRMED:
        webhook_row.processed_status = WebhookProcessedStatus.IGNORED.value
        webhook_row.processed_at = now
        db.commit()
        return WebhookAckResponse(
            status="ignored", event_id=event.provider_event_id
        )

    salary_account = db.scalar(
        select(SalaryAccount).where(
            SalaryAccount.provider == event.provider,
            SalaryAccount.account_number == event.account_number,
        )
    )
    if salary_account is None:
        webhook_row.processed_status = WebhookProcessedStatus.IGNORED.value
        webhook_row.failure_reason = "No matching salary account found for receiver account."
        webhook_row.processed_at = now
        db.commit()
        return WebhookAckResponse(
            status="ignored", event_id=event.provider_event_id
        )

    if salary_account.status != SalaryAccountStatus.ACTIVE.value:
        webhook_row.processed_status = WebhookProcessedStatus.IGNORED.value
        webhook_row.failure_reason = (
            f"Salary account is not active (status={salary_account.status})."
        )
        webhook_row.processed_at = now
        db.commit()
        return WebhookAckResponse(
            status="ignored", event_id=event.provider_event_id
        )

    if salary_account.currency != event.currency:
        webhook_row.processed_status = WebhookProcessedStatus.IGNORED.value
        webhook_row.failure_reason = (
            f"Currency mismatch: expected {salary_account.currency}, got {event.currency}."
        )
        webhook_row.processed_at = now
        db.commit()
        return WebhookAckResponse(
            status="ignored", event_id=event.provider_event_id
        )

    assert event.provider_reference is not None
    assert event.amount_minor is not None
    assert event.currency is not None

    existing_inflow = db.scalar(
        select(SalaryInflow).where(
            SalaryInflow.provider == event.provider,
            SalaryInflow.provider_reference == event.provider_reference,
        )
    )
    if existing_inflow is not None:
        webhook_row.processed_status = WebhookProcessedStatus.PROCESSED.value
        webhook_row.processed_at = now
        db.commit()
        return WebhookAckResponse(
            status="duplicate",
            event_id=event.provider_event_id,
            inflow_id=existing_inflow.id,
        )

    user = db.get(User, salary_account.user_id)
    confirmed_at = event.paid_at or now
    pay_cycle = _compute_pay_cycle(
        confirmed_at, user.timezone if user is not None else None
    )

    clearing_account = get_or_create_system_account(
        db,
        account_type=LedgerAccountType.PROVIDER_CLEARING,
        currency=event.currency,
        name=f"Provider Clearing ({event.currency})",
    )

    idempotency_key = f"payin:{event.provider}:{event.provider_reference}"[:128]
    reference = f"PAYIN-{event.provider.upper()}-{event.provider_reference}"[:128]
    post_result = post_transaction(
        db,
        idempotency_key=idempotency_key,
        reference=reference,
        currency=event.currency,
        description=f"Confirmed salary pay-in ({event.provider_reference})",
        postings=[
            PostingLine(
                account_id=clearing_account.id,
                direction=PostingDirection.DEBIT,
                amount_minor=event.amount_minor,
            ),
            PostingLine(
                account_id=salary_account.ledger_account_id,
                direction=PostingDirection.CREDIT,
                amount_minor=event.amount_minor,
            ),
        ],
    )

    inflow = SalaryInflow(
        user_id=salary_account.user_id,
        salary_account_id=salary_account.id,
        provider=event.provider,
        provider_reference=event.provider_reference,
        amount_minor=event.amount_minor,
        allocated_amount_minor=0,
        fee_minor=event.fee_minor,
        currency=event.currency,
        pay_cycle=pay_cycle,
        status=SalaryInflowStatus.CONFIRMED.value,
        is_admin_test=is_admin_test,
        journal_entry_id=post_result.entry.id,
        confirmed_at=confirmed_at,
    )
    try:
        with db.begin_nested():
            db.add(inflow)
            db.flush()
    except IntegrityError:
        raced_inflow = db.scalar(
            select(SalaryInflow).where(
                SalaryInflow.provider == event.provider,
                SalaryInflow.provider_reference == event.provider_reference,
            )
        )
        webhook_row.processed_status = WebhookProcessedStatus.PROCESSED.value
        webhook_row.processed_at = now
        db.commit()
        return WebhookAckResponse(
            status="duplicate",
            event_id=event.provider_event_id,
            inflow_id=raced_inflow.id if raced_inflow is not None else None,
        )

    webhook_row.processed_status = WebhookProcessedStatus.PROCESSED.value
    webhook_row.processed_at = now

    log_audit(
        db,
        actor_type=AuditActorType.WEBHOOK,
        actor_id=salary_account.user_id,
        action="salary.pay_in_confirmed",
        entity_type="salary_inflow",
        entity_id=inflow.id,
        ip_address=ip_address,
        details={
            "provider": event.provider,
            "provider_reference": event.provider_reference,
            "amount_minor": event.amount_minor,
            "fee_minor": event.fee_minor,
            "currency": event.currency,
            "pay_cycle": pay_cycle,
            "is_admin_test": event.is_admin_test,
        },
    )

    db.commit()
    db.refresh(inflow)

    if user is not None:
        iso_factory = sessionmaker(
            bind=db.get_bind(), autocommit=False, autoflush=False
        )
        notify_salary_received(
            user_id=user.id,
            recipient_email=user.email,
            first_name=user.first_name,
            inflow_id=inflow.id,
            amount_minor=inflow.amount_minor,
            currency=inflow.currency,
            reference=inflow.provider_reference,
            session_factory=iso_factory,
        )

    execution = execute_auto_split_for_inflow(
        db, inflow_id=inflow.id, ip_address=ip_address
    )
    if execution is not None:
        dispatch_pending_transfers_for_execution(
            db,
            execution_id=execution.id,
            payment_provider=payment_provider,
            ip_address=ip_address,
        )

    return WebhookAckResponse(
        status="processed",
        event_id=event.provider_event_id,
        inflow_id=inflow.id,
    )
