"""Transactional email notifications via EmailProvider (Resend) with per-event deduplication.

IMPORTANT: Every function here opens and commits its OWN database session so
email dispatch is always strictly post-commit and Resend latency/errors never
roll back or lock financial ledger writes.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.email_resend import ResendEmailProvider
from app.core.database import SessionLocal
from app.models.email_delivery import (
    EmailDelivery,
    EmailDeliveryStatus,
    EmailEventType,
)
from app.models.salary_inflow import SalaryInflow, SalaryInflowStatus
from app.models.split_execution import (
    SplitAllocation,
    SplitAllocationStatus,
    SplitExecution,
)
from app.models.user import User
from app.ports.email import EmailDeliveryError, EmailMessage, EmailProvider
from app.services.pdf import format_minor_currency

logger = logging.getLogger(__name__)


def _dispatch_deduped_email(
    *,
    user_id: UUID,
    event_type: EmailEventType,
    dedupe_key: str,
    recipient_email: str,
    subject: str,
    html_body: str,
    text_body: str,
    session_factory: Callable[[], Session] | None = None,
    email_provider: EmailProvider | None = None,
) -> bool:
    """Send a transactional email at most once per dedupe_key using an isolated session.

    Returns True if the email was sent, False if already deduped or failed.
    """
    make_session = session_factory or SessionLocal
    provider = email_provider or ResendEmailProvider()
    db = make_session()
    try:
        existing = db.scalar(
            select(EmailDelivery.id).where(EmailDelivery.dedupe_key == dedupe_key)
        )
        if existing is not None:
            return False

        provider_msg_id: str | None = None
        delivery_status = EmailDeliveryStatus.SENT.value
        error_msg: str | None = None
        sent_at: datetime | None = None

        try:
            provider_msg_id = provider.send(
                EmailMessage(
                    to=recipient_email,
                    subject=subject,
                    html=html_body,
                    text=text_body,
                    idempotency_key=dedupe_key[:256],
                )
            )
            sent_at = datetime.now(UTC)
        except (EmailDeliveryError, Exception) as exc:
            delivery_status = EmailDeliveryStatus.FAILED.value
            error_msg = str(exc)[:255]
            logger.warning(
                "Transactional email failed (event=%s, dedupe_key=%s): %s",
                event_type.value,
                dedupe_key,
                error_msg,
            )

        record = EmailDelivery(
            user_id=user_id,
            event_type=event_type.value,
            dedupe_key=dedupe_key[:160],
            recipient_email=recipient_email,
            subject=subject[:255],
            status=delivery_status,
            provider="resend",
            provider_message_id=provider_msg_id[:128] if provider_msg_id else None,
            error_message=error_msg,
            sent_at=sent_at,
        )
        try:
            db.add(record)
            db.commit()
        except IntegrityError:
            db.rollback()
            return False

        return delivery_status == EmailDeliveryStatus.SENT.value
    except Exception:
        db.rollback()
        logger.exception(
            "Unexpected error recording email delivery (event=%s, dedupe_key=%s)",
            event_type.value,
            dedupe_key,
        )
        return False
    finally:
        db.close()


def notify_kyc_result(
    *,
    user_id: UUID,
    recipient_email: str,
    first_name: str,
    verification_id: UUID,
    kyc_status: str,
    reason: str | None = None,
    session_factory: Callable[[], Session] | None = None,
    email_provider: EmailProvider | None = None,
) -> bool:
    safe_name = html.escape(first_name or "there")
    approved = kyc_status == "approved"
    subject = (
        "PaySplit: Your KYC verification is approved"
        if approved
        else "PaySplit: Update on your KYC verification"
    )
    if approved:
        text_body = (
            f"Hi {first_name or 'there'},\n\n"
            "Your identity and liveness verification has been approved. "
            "You can now provision your salary account, activate split rules, and run splits.\n\n"
            "PaySplit"
        )
        html_body = (
            f"<p>Hi {safe_name},</p>"
            "<p>Your identity and liveness verification has been <strong>approved</strong>. "
            "You can now provision your salary account, activate split rules, and run splits.</p>"
            "<p>PaySplit</p>"
        )
    else:
        safe_reason = html.escape(reason or "Please review your details and try again.")
        text_body = (
            f"Hi {first_name or 'there'},\n\n"
            f"Your KYC verification status is now: {kyc_status}.\n"
            f"Details: {reason or 'Please review your details and try again.'}\n\n"
            "PaySplit"
        )
        html_body = (
            f"<p>Hi {safe_name},</p>"
            f"<p>Your KYC verification status is now: <strong>{html.escape(kyc_status)}</strong>.</p>"
            f"<p>Details: {safe_reason}</p>"
            "<p>PaySplit</p>"
        )

    return _dispatch_deduped_email(
        user_id=user_id,
        event_type=EmailEventType.KYC_RESULT,
        dedupe_key=f"kyc_result:{verification_id}:{kyc_status}",
        recipient_email=recipient_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        session_factory=session_factory,
        email_provider=email_provider,
    )


def notify_salary_received(
    *,
    user_id: UUID,
    recipient_email: str,
    first_name: str,
    inflow_id: UUID,
    amount_minor: int,
    currency: str,
    reference: str,
    session_factory: Callable[[], Session] | None = None,
    email_provider: EmailProvider | None = None,
) -> bool:
    amount_str = format_minor_currency(amount_minor, currency)
    safe_name = html.escape(first_name or "there")
    safe_ref = html.escape(reference)
    subject = f"PaySplit: Salary received ({amount_str})"
    text_body = (
        f"Hi {first_name or 'there'},\n\n"
        f"We confirmed a salary payment of {amount_str} into your PaySplit collection account.\n"
        f"Reference: {reference}\n\n"
        "PaySplit"
    )
    html_body = (
        f"<p>Hi {safe_name},</p>"
        f"<p>We confirmed a salary payment of <strong>{html.escape(amount_str)}</strong> "
        "into your PaySplit collection account.</p>"
        f"<p>Reference: <code>{safe_ref}</code></p>"
        "<p>PaySplit</p>"
    )
    return _dispatch_deduped_email(
        user_id=user_id,
        event_type=EmailEventType.SALARY_RECEIVED,
        dedupe_key=f"salary_received:{inflow_id}",
        recipient_email=recipient_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        session_factory=session_factory,
        email_provider=email_provider,
    )


def notify_disbursement_receipt(
    *,
    user_id: UUID,
    recipient_email: str,
    first_name: str,
    transfer_id: UUID,
    amount_minor: int,
    currency: str,
    beneficiary_name: str,
    account_number_masked: str,
    reference: str,
    session_factory: Callable[[], Session] | None = None,
    email_provider: EmailProvider | None = None,
) -> bool:
    amount_str = format_minor_currency(amount_minor, currency)
    safe_name = html.escape(first_name or "there")
    safe_ben = html.escape(beneficiary_name)
    safe_acct = html.escape(account_number_masked)
    safe_ref = html.escape(reference)
    subject = f"PaySplit: Disbursement receipt ({amount_str})"
    text_body = (
        f"Hi {first_name or 'there'},\n\n"
        f"Your transfer of {amount_str} to {beneficiary_name} ({account_number_masked}) has completed.\n"
        f"Reference: {reference}\n\n"
        "PaySplit"
    )
    html_body = (
        f"<p>Hi {safe_name},</p>"
        f"<p>Your transfer of <strong>{html.escape(amount_str)}</strong> to "
        f"<strong>{safe_ben}</strong> ({safe_acct}) has completed.</p>"
        f"<p>Reference: <code>{safe_ref}</code></p>"
        "<p>PaySplit</p>"
    )
    return _dispatch_deduped_email(
        user_id=user_id,
        event_type=EmailEventType.DISBURSEMENT_RECEIPT,
        dedupe_key=f"disbursement_receipt:{transfer_id}",
        recipient_email=recipient_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        session_factory=session_factory,
        email_provider=email_provider,
    )


def notify_transfer_failed(
    *,
    user_id: UUID,
    recipient_email: str,
    first_name: str,
    transfer_id: UUID,
    amount_minor: int,
    currency: str,
    beneficiary_name: str,
    account_number_masked: str,
    failure_reason: str | None = None,
    session_factory: Callable[[], Session] | None = None,
    email_provider: EmailProvider | None = None,
) -> bool:
    amount_str = format_minor_currency(amount_minor, currency)
    reason_text = failure_reason or "The transfer could not be completed by the payment provider."
    safe_name = html.escape(first_name or "there")
    safe_ben = html.escape(beneficiary_name)
    safe_acct = html.escape(account_number_masked)
    safe_reason = html.escape(reason_text)
    subject = f"PaySplit: Transfer failed and reversed ({amount_str})"
    text_body = (
        f"Hi {first_name or 'there'},\n\n"
        f"Your transfer of {amount_str} to {beneficiary_name} ({account_number_masked}) failed "
        "and the funds have been returned to your salary collection account.\n"
        f"Reason: {reason_text}\n\n"
        "PaySplit"
    )
    html_body = (
        f"<p>Hi {safe_name},</p>"
        f"<p>Your transfer of <strong>{html.escape(amount_str)}</strong> to "
        f"<strong>{safe_ben}</strong> ({safe_acct}) failed and the funds have been "
        "returned to your salary collection account.</p>"
        f"<p>Reason: {safe_reason}</p>"
        "<p>PaySplit</p>"
    )
    return _dispatch_deduped_email(
        user_id=user_id,
        event_type=EmailEventType.TRANSFER_FAILED,
        dedupe_key=f"transfer_failed:{transfer_id}",
        recipient_email=recipient_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        session_factory=session_factory,
        email_provider=email_provider,
    )


def send_monthly_split_summaries(
    pay_cycle: str,
    *,
    session_factory: Callable[[], Session] | None = None,
    email_provider: EmailProvider | None = None,
) -> int:
    """Send monthly split summary emails for all users with activity in pay_cycle (YYYY-MM)."""
    make_session = session_factory or SessionLocal
    db = make_session()
    try:
        user_ids = list(
            db.scalars(
                select(SalaryInflow.user_id)
                .where(
                    SalaryInflow.pay_cycle == pay_cycle,
                    SalaryInflow.status == SalaryInflowStatus.CONFIRMED.value,
                )
                .distinct()
            )
        )
        summaries: list[tuple[User, int, int]] = []
        for uid in user_ids:
            user = db.get(User, uid)
            if user is None or not user.is_active:
                continue
            salary_total = int(
                db.scalar(
                    select(func.coalesce(func.sum(SalaryInflow.amount_minor), 0)).where(
                        SalaryInflow.user_id == uid,
                        SalaryInflow.pay_cycle == pay_cycle,
                        SalaryInflow.status == SalaryInflowStatus.CONFIRMED.value,
                    )
                )
                or 0
            )
            allocated_total = int(
                db.scalar(
                    select(
                        func.coalesce(func.sum(SplitAllocation.allocated_amount_minor), 0)
                    )
                    .join(
                        SplitExecution,
                        SplitExecution.id == SplitAllocation.split_execution_id,
                    )
                    .where(
                        SplitExecution.user_id == uid,
                        SplitExecution.pay_cycle == pay_cycle,
                        SplitAllocation.status == SplitAllocationStatus.SUCCESS.value,
                    )
                )
                or 0
            )
            summaries.append((user, salary_total, allocated_total))
    finally:
        db.close()

    sent_count = 0
    for user, salary_total, allocated_total in summaries:
        currency = (user.currency or "NGN").upper()
        sal_str = format_minor_currency(salary_total, currency)
        alloc_str = format_minor_currency(allocated_total, currency)
        safe_name = html.escape(user.first_name or "there")
        subject = f"PaySplit: Monthly Split Summary ({pay_cycle})"
        text_body = (
            f"Hi {user.first_name or 'there'},\n\n"
            f"Here is your PaySplit summary for {pay_cycle}:\n"
            f"- Confirmed salary received: {sal_str}\n"
            f"- Successful allocations: {alloc_str}\n\n"
            "PaySplit"
        )
        html_body = (
            f"<p>Hi {safe_name},</p>"
            f"<p>Here is your PaySplit summary for <strong>{html.escape(pay_cycle)}</strong>:</p>"
            f"<ul><li>Confirmed salary received: <strong>{html.escape(sal_str)}</strong></li>"
            f"<li>Successful allocations: <strong>{html.escape(alloc_str)}</strong></li></ul>"
            "<p>PaySplit</p>"
        )
        ok = _dispatch_deduped_email(
            user_id=user.id,
            event_type=EmailEventType.MONTHLY_SUMMARY,
            dedupe_key=f"monthly_summary:{user.id}:{pay_cycle}",
            recipient_email=user.email,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            session_factory=session_factory,
            email_provider=email_provider,
        )
        if ok:
            sent_count += 1
    return sent_count
