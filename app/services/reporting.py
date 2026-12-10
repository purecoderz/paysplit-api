"""Read-only reporting services: Dashboard, Transaction History, Receipts, and Statements.

All balances and statement figures are derived directly from the immutable
double-entry ledger using integer minor units (kobo) — never floats.
"""

from __future__ import annotations

import calendar
import csv
import io
from datetime import UTC, date, datetime, time
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models.beneficiary import Beneficiary
from app.models.ledger import (
    LedgerAccount,
    LedgerAccountType,
    LedgerJournalEntry,
    LedgerPosting,
    PostingDirection,
)
from app.models.outbound_transfer import OutboundTransfer, OutboundTransferStatus
from app.models.salary_account import SalaryAccount
from app.models.salary_inflow import SalaryInflow, SalaryInflowStatus
from app.models.split_execution import (
    SplitAllocation,
    SplitAllocationStatus,
    SplitDestinationType,
    SplitExecution,
)
from app.models.split_rule import SplitRule, SplitRuleStatus
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.reporting import (
    DashboardResponse,
    DashboardSalaryAccountSummary,
    DashboardSplitSummary,
    DashboardWalletSummary,
    TransactionItemResponse,
    TransactionListResponse,
    TransactionReceiptResponse,
    TransactionStatus,
    TransactionType,
)
from app.services.ledger import get_balances_for_accounts
from app.services.pdf import PdfLine, build_simple_pdf, format_minor_currency


def _mask_account_number(account_number: str) -> str:
    digits = account_number.strip()
    if len(digits) <= 4:
        return "*" * len(digits)
    return ("*" * (len(digits) - 4)) + digits[-4:]


def _next_expected_salary_date(expected_day: int | None, today: date) -> date | None:
    if expected_day is None:
        return None
    year, month = today.year, today.month
    last_day = calendar.monthrange(year, month)[1]
    candidate = date(year, month, min(expected_day, last_day))
    if candidate >= today:
        return candidate
    if month == 12:
        year += 1
        month = 1
    else:
        month += 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(expected_day, last_day))


def _map_transfer_status(transfer_status: str) -> TransactionStatus:
    mapping = {
        OutboundTransferStatus.SUCCESS.value: TransactionStatus.COMPLETED,
        OutboundTransferStatus.PENDING.value: TransactionStatus.PENDING,
        OutboundTransferStatus.RETRYING.value: TransactionStatus.RETRYING,
        OutboundTransferStatus.FAILED.value: TransactionStatus.FAILED,
        OutboundTransferStatus.REVERSED.value: TransactionStatus.REVERSED,
    }
    return mapping.get(transfer_status, TransactionStatus.PENDING)


def _build_user_transactions(
    db: Session, user: User
) -> list[TransactionItemResponse]:
    user_accounts = list(
        db.scalars(select(LedgerAccount).where(LedgerAccount.user_id == user.id))
    )
    if not user_accounts:
        return []

    user_account_ids = [acc.id for acc in user_accounts]
    entry_ids = list(
        db.scalars(
            select(LedgerPosting.journal_entry_id)
            .where(LedgerPosting.ledger_account_id.in_(user_account_ids))
            .distinct()
        )
    )
    if not entry_ids:
        return []

    entries = list(
        db.scalars(
            select(LedgerJournalEntry)
            .options(selectinload(LedgerJournalEntry.postings))
            .where(LedgerJournalEntry.id.in_(entry_ids))
            .order_by(LedgerJournalEntry.created_at.desc(), LedgerJournalEntry.id.desc())
        )
    )

    inflows_by_je: dict[UUID, SalaryInflow] = {
        row.journal_entry_id: row
        for row in db.scalars(
            select(SalaryInflow).where(SalaryInflow.user_id == user.id)
        )
    }

    allocs_by_je: dict[UUID, SplitAllocation] = {
        row.journal_entry_id: row
        for row in db.scalars(
            select(SplitAllocation)
            .join(SplitExecution, SplitExecution.id == SplitAllocation.split_execution_id)
            .where(
                SplitExecution.user_id == user.id,
                SplitAllocation.journal_entry_id.is_not(None),
            )
        )
        if row.journal_entry_id is not None
    }

    transfers = list(
        db.scalars(select(OutboundTransfer).where(OutboundTransfer.user_id == user.id))
    )
    transfer_by_reservation: dict[UUID, OutboundTransfer] = {}
    transfer_by_settlement: dict[UUID, OutboundTransfer] = {}
    transfer_by_reversal: dict[UUID, OutboundTransfer] = {}
    for tr in transfers:
        transfer_by_reservation[tr.reservation_journal_entry_id] = tr
        if tr.settlement_journal_entry_id is not None:
            transfer_by_settlement[tr.settlement_journal_entry_id] = tr
        if tr.reversal_journal_entry_id is not None:
            transfer_by_reversal[tr.reversal_journal_entry_id] = tr

    beneficiaries_by_id: dict[UUID, Beneficiary] = {
        b.id: b
        for b in db.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id))
    }

    items: list[TransactionItemResponse] = []
    for entry in entries:
        amount_minor = sum(
            p.amount_minor
            for p in entry.postings
            if p.direction == PostingDirection.CREDIT.value
        )

        if entry.id in inflows_by_je:
            inflow = inflows_by_je[entry.id]
            items.append(
                TransactionItemResponse(
                    id=entry.id,
                    reference=entry.reference,
                    type=TransactionType.SALARY_INFLOW,
                    status=TransactionStatus.COMPLETED,
                    direction="credit",
                    amount_minor=inflow.amount_minor,
                    amount_formatted=format_minor_currency(
                        inflow.amount_minor, inflow.currency
                    ),
                    currency=inflow.currency,
                    description=entry.description,
                    source_label=f"External Pay-In ({inflow.provider})",
                    destination_label="Salary Collection Account",
                    provider=inflow.provider,
                    provider_reference=inflow.provider_reference,
                    created_at=entry.created_at,
                )
            )
        elif entry.id in transfer_by_reservation:
            tr = transfer_by_reservation[entry.id]
            ben = beneficiaries_by_id.get(tr.beneficiary_id)
            ben_name = ben.name if ben is not None else "Beneficiary"
            counterparty = (
                f"{ben.bank_name} {ben.account_number_masked}"
                if ben is not None
                else None
            )
            items.append(
                TransactionItemResponse(
                    id=entry.id,
                    reference=entry.reference,
                    type=TransactionType.BENEFICIARY_TRANSFER,
                    status=_map_transfer_status(tr.status),
                    direction="debit",
                    amount_minor=tr.amount_minor,
                    amount_formatted=format_minor_currency(tr.amount_minor, tr.currency),
                    currency=tr.currency,
                    description=entry.description,
                    source_label="Salary Collection Account",
                    destination_label=f"Beneficiary: {ben_name}",
                    counterparty_masked=counterparty,
                    beneficiary_id=tr.beneficiary_id,
                    split_execution_id=tr.split_execution_id,
                    provider=tr.provider,
                    provider_reference=tr.provider_reference,
                    failure_reason=tr.failure_reason,
                    created_at=entry.created_at,
                )
            )
        elif entry.id in transfer_by_settlement:
            tr = transfer_by_settlement[entry.id]
            ben = beneficiaries_by_id.get(tr.beneficiary_id)
            ben_name = ben.name if ben is not None else "Beneficiary"
            counterparty = (
                f"{ben.bank_name} {ben.account_number_masked}"
                if ben is not None
                else None
            )
            items.append(
                TransactionItemResponse(
                    id=entry.id,
                    reference=entry.reference,
                    type=TransactionType.TRANSFER_SETTLEMENT,
                    status=TransactionStatus.COMPLETED,
                    direction="neutral",
                    amount_minor=tr.amount_minor,
                    amount_formatted=format_minor_currency(tr.amount_minor, tr.currency),
                    currency=tr.currency,
                    description=entry.description,
                    source_label="Transfer In-Transit",
                    destination_label=f"Beneficiary: {ben_name}",
                    counterparty_masked=counterparty,
                    beneficiary_id=tr.beneficiary_id,
                    split_execution_id=tr.split_execution_id,
                    provider=tr.provider,
                    provider_reference=tr.provider_reference,
                    created_at=entry.created_at,
                )
            )
        elif entry.id in transfer_by_reversal:
            tr = transfer_by_reversal[entry.id]
            ben = beneficiaries_by_id.get(tr.beneficiary_id)
            counterparty = (
                f"{ben.bank_name} {ben.account_number_masked}"
                if ben is not None
                else None
            )
            items.append(
                TransactionItemResponse(
                    id=entry.id,
                    reference=entry.reference,
                    type=TransactionType.TRANSFER_REVERSAL,
                    status=TransactionStatus.COMPLETED,
                    direction="credit",
                    amount_minor=tr.amount_minor,
                    amount_formatted=format_minor_currency(tr.amount_minor, tr.currency),
                    currency=tr.currency,
                    description=entry.description,
                    source_label="Transfer In-Transit",
                    destination_label="Salary Collection Account",
                    counterparty_masked=counterparty,
                    beneficiary_id=tr.beneficiary_id,
                    split_execution_id=tr.split_execution_id,
                    provider=tr.provider,
                    provider_reference=tr.provider_reference,
                    failure_reason=tr.failure_reason,
                    created_at=entry.created_at,
                )
            )
        elif entry.id in allocs_by_je:
            alloc = allocs_by_je[entry.id]
            if alloc.destination_type == SplitDestinationType.WALLET.value:
                items.append(
                    TransactionItemResponse(
                        id=entry.id,
                        reference=entry.reference,
                        type=TransactionType.WALLET_ALLOCATION,
                        status=TransactionStatus.COMPLETED,
                        direction="debit",
                        amount_minor=alloc.allocated_amount_minor,
                        amount_formatted=format_minor_currency(
                            alloc.allocated_amount_minor, entry.currency
                        ),
                        currency=entry.currency,
                        description=entry.description,
                        source_label="Salary Collection Account",
                        destination_label=f"Wallet: {alloc.destination_name_snapshot}",
                        wallet_id=alloc.wallet_id,
                        split_execution_id=alloc.split_execution_id,
                        created_at=entry.created_at,
                    )
                )
            else:
                items.append(
                    TransactionItemResponse(
                        id=entry.id,
                        reference=entry.reference,
                        type=TransactionType.BENEFICIARY_TRANSFER,
                        status=TransactionStatus.COMPLETED,
                        direction="debit",
                        amount_minor=alloc.allocated_amount_minor,
                        amount_formatted=format_minor_currency(
                            alloc.allocated_amount_minor, entry.currency
                        ),
                        currency=entry.currency,
                        description=entry.description,
                        source_label="Salary Collection Account",
                        destination_label=f"Beneficiary: {alloc.destination_name_snapshot}",
                        beneficiary_id=alloc.beneficiary_id,
                        split_execution_id=alloc.split_execution_id,
                        created_at=entry.created_at,
                    )
                )
        else:
            items.append(
                TransactionItemResponse(
                    id=entry.id,
                    reference=entry.reference,
                    type=TransactionType.WALLET_ALLOCATION,
                    status=TransactionStatus.COMPLETED,
                    direction="neutral",
                    amount_minor=amount_minor,
                    amount_formatted=format_minor_currency(amount_minor, entry.currency),
                    currency=entry.currency,
                    description=entry.description,
                    source_label="PaySplit Ledger",
                    destination_label="PaySplit Ledger",
                    created_at=entry.created_at,
                )
            )

    return items


def get_dashboard(db: Session, user: User) -> DashboardResponse:
    currency = (user.currency or "NGN").upper()

    # 1. Confirmed salary received (never double-count internal wallet allocations)
    confirmed_salary_received_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(SalaryInflow.amount_minor), 0)).where(
                SalaryInflow.user_id == user.id,
                SalaryInflow.status == SalaryInflowStatus.CONFIRMED.value,
            )
        )
        or 0
    )

    # 2. Total allocated: ONLY successful allocations (exclude pending, failed, skipped, retrying)
    total_allocated_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(SplitAllocation.allocated_amount_minor), 0))
            .join(
                SplitExecution,
                SplitExecution.id == SplitAllocation.split_execution_id,
            )
            .where(
                SplitExecution.user_id == user.id,
                SplitAllocation.status == SplitAllocationStatus.SUCCESS.value,
            )
        )
        or 0
    )

    # 3. Ledger-derived balances
    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    wallets = list(
        db.scalars(
            select(Wallet)
            .where(Wallet.user_id == user.id, Wallet.deleted_at.is_(None))
            .order_by(Wallet.created_at.asc())
        )
    )
    in_transit_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id == user.id,
            LedgerAccount.account_type == LedgerAccountType.TRANSFER_IN_TRANSIT.value,
            LedgerAccount.currency == currency,
        )
    )

    account_ids: list[UUID] = [w.ledger_account_id for w in wallets]
    if salary_account is not None:
        account_ids.append(salary_account.ledger_account_id)
    if in_transit_account is not None:
        account_ids.append(in_transit_account.id)

    balances = get_balances_for_accounts(db, account_ids) if account_ids else {}

    remaining_collection_balance_minor = (
        balances.get(salary_account.ledger_account_id, 0)
        if salary_account is not None
        else 0
    )
    pending_in_transit_minor = (
        balances.get(in_transit_account.id, 0) if in_transit_account is not None else 0
    )

    wallet_summaries: list[DashboardWalletSummary] = []
    total_wallet_balance_minor = 0
    for w in wallets:
        bal = balances.get(w.ledger_account_id, 0)
        total_wallet_balance_minor += bal
        progress_pct: int | None = None
        if w.target_minor is not None and w.target_minor > 0:
            progress_pct = min(100, (bal * 100) // w.target_minor)
        wallet_summaries.append(
            DashboardWalletSummary(
                id=w.id,
                name=w.name,
                category=w.category,
                balance_minor=bal,
                target_minor=w.target_minor,
                target_progress_pct=progress_pct,
            )
        )

    active_rules_count = int(
        db.scalar(
            select(func.count(SplitRule.id)).where(
                SplitRule.user_id == user.id,
                SplitRule.status == SplitRuleStatus.ACTIVE.value,
                SplitRule.deleted_at.is_(None),
            )
        )
        or 0
    )

    can_run_now = (
        user.is_kyc_verified
        and salary_account is not None
        and remaining_collection_balance_minor > 0
        and active_rules_count > 0
    )

    prompts: list[str] = []
    if not user.is_kyc_verified:
        prompts.append("Complete KYC verification to unlock salary account and automatic splits.")
    elif salary_account is None:
        prompts.append("Provision your dedicated salary collection account.")
    if active_rules_count == 0:
        prompts.append("Create and activate at least one split rule.")

    recent_splits = [
        DashboardSplitSummary(
            id=se.id,
            reference=se.reference,
            pay_cycle=se.pay_cycle,
            trigger_type=se.trigger_type,
            source_amount_minor=se.source_amount_minor,
            total_wallet_allocated_minor=se.total_wallet_allocated_minor,
            total_beneficiary_allocated_minor=se.total_beneficiary_allocated_minor,
            remaining_amount_minor=se.remaining_amount_minor,
            status=se.status,
            created_at=se.created_at,
        )
        for se in db.scalars(
            select(SplitExecution)
            .where(SplitExecution.user_id == user.id)
            .order_by(SplitExecution.created_at.desc())
            .limit(5)
        )
    ]

    recent_transactions = _build_user_transactions(db, user)[:5]

    salary_summary = (
        DashboardSalaryAccountSummary(
            id=salary_account.id,
            bank_name=salary_account.bank_name,
            account_name=salary_account.account_name,
            account_number_masked=_mask_account_number(salary_account.account_number),
            currency=salary_account.currency,
            status=salary_account.status,
        )
        if salary_account is not None
        else None
    )

    return DashboardResponse(
        currency=currency,
        confirmed_salary_received_minor=confirmed_salary_received_minor,
        total_allocated_minor=total_allocated_minor,
        total_wallet_balance_minor=total_wallet_balance_minor,
        remaining_collection_balance_minor=remaining_collection_balance_minor,
        pending_in_transit_minor=pending_in_transit_minor,
        salary_account=salary_summary,
        expected_salary_day=user.expected_salary_day,
        next_expected_salary_date=_next_expected_salary_date(
            user.expected_salary_day, datetime.now(UTC).date()
        ),
        kyc_status=user.kyc_status,
        is_email_verified=user.is_email_verified,
        can_run_now=can_run_now,
        onboarding_prompts=prompts,
        wallets=wallet_summaries,
        recent_splits=recent_splits,
        recent_transactions=recent_transactions,
    )


def list_transactions(
    db: Session,
    user: User,
    *,
    tx_type: TransactionType | None = None,
    tx_status: TransactionStatus | None = None,
    wallet_id: UUID | None = None,
    beneficiary_id: UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    search: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> TransactionListResponse:
    items = _build_user_transactions(db, user)

    if tx_type is not None:
        items = [i for i in items if i.type == tx_type]
    if tx_status is not None:
        items = [i for i in items if i.status == tx_status]
    if wallet_id is not None:
        items = [i for i in items if i.wallet_id == wallet_id]
    if beneficiary_id is not None:
        items = [i for i in items if i.beneficiary_id == beneficiary_id]
    if date_from is not None:
        start_dt = datetime.combine(date_from, time.min, tzinfo=UTC)
        items = [i for i in items if i.created_at >= start_dt]
    if date_to is not None:
        end_dt = datetime.combine(date_to, time.max, tzinfo=UTC)
        items = [i for i in items if i.created_at <= end_dt]
    if search:
        q = search.strip().lower()
        if q:
            items = [
                i
                for i in items
                if q in i.reference.lower()
                or q in i.description.lower()
                or q in i.source_label.lower()
                or q in i.destination_label.lower()
                or (i.counterparty_masked and q in i.counterparty_masked.lower())
            ]

    total = len(items)
    sliced = items[offset : offset + limit]
    return TransactionListResponse(
        items=sliced, total=total, limit=limit, offset=offset
    )


def get_transaction_detail(
    db: Session, user: User, transaction_id: UUID
) -> TransactionItemResponse:
    for item in _build_user_transactions(db, user):
        if item.id == transaction_id:
            return item
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Transaction not found.",
    )


def get_transaction_receipt(
    db: Session, user: User, transaction_id: UUID
) -> TransactionReceiptResponse:
    tx = get_transaction_detail(db, user, transaction_id)
    if tx.status != TransactionStatus.COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Receipts are only available for completed transactions.",
        )

    holder_name = f"{user.first_name} {user.last_name}".strip()
    return TransactionReceiptResponse(
        receipt_number=f"RCP-{tx.id.hex[:12].upper()}",
        transaction_id=tx.id,
        reference=tx.reference,
        type=tx.type,
        status=tx.status,
        amount_minor=tx.amount_minor,
        amount_formatted=tx.amount_formatted,
        currency=tx.currency,
        description=tx.description,
        source_label=tx.source_label,
        destination_label=tx.destination_label,
        counterparty_masked=tx.counterparty_masked,
        provider=tx.provider,
        provider_reference=tx.provider_reference,
        account_holder_name=holder_name,
        completed_at=tx.created_at,
        issued_at=datetime.now(UTC),
    )


def render_receipt_pdf(receipt: TransactionReceiptResponse) -> bytes:
    lines = [
        PdfLine(f"Receipt Number: {receipt.receipt_number}", font="F2", size=11, leading=18),
        PdfLine(f"Account Holder: {receipt.account_holder_name}"),
        PdfLine(f"Transaction ID: {receipt.transaction_id}"),
        PdfLine(f"Reference:      {receipt.reference}"),
        PdfLine(f"Type:           {receipt.type.value}"),
        PdfLine(f"Status:         {receipt.status.value.upper()}"),
        PdfLine(f"Amount:         {receipt.amount_formatted}", font="F2", size=12, leading=20),
        PdfLine(f"Source:         {receipt.source_label}"),
        PdfLine(f"Destination:    {receipt.destination_label}"),
    ]
    if receipt.counterparty_masked:
        lines.append(PdfLine(f"Counterparty:   {receipt.counterparty_masked}"))
    if receipt.provider:
        lines.append(PdfLine(f"Provider:       {receipt.provider}"))
    if receipt.provider_reference:
        lines.append(PdfLine(f"Provider Ref:   {receipt.provider_reference}"))
    lines.extend(
        [
            PdfLine(f"Description:    {receipt.description}"),
            PdfLine(f"Completed At:   {receipt.completed_at.strftime('%Y-%m-%d %H:%M:%S UTC')}"),
            PdfLine(f"Issued At:      {receipt.issued_at.strftime('%Y-%m-%d %H:%M:%S UTC')}"),
        ]
    )
    return build_simple_pdf(
        title="PaySplit Transaction Receipt",
        subtitle="Official Ledger-Verified Payment Receipt",
        lines=lines,
    )


def generate_statement(
    db: Session,
    user: User,
    *,
    date_from: date,
    date_to: date,
    fmt: str,
) -> tuple[bytes, str, str]:
    """Generate a reconciled CSV or PDF statement for the user's salary account.

    Returns (payload_bytes, media_type, filename).
    """
    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_from must be on or before date_to.",
        )

    currency = (user.currency or "NGN").upper()
    start_dt = datetime.combine(date_from, time.min, tzinfo=UTC)
    end_dt = datetime.combine(date_to, time.max, tzinfo=UTC)

    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    wallets = list(
        db.scalars(
            select(Wallet).where(Wallet.user_id == user.id, Wallet.deleted_at.is_(None))
        )
    )
    in_transit_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id == user.id,
            LedgerAccount.account_type == LedgerAccountType.TRANSFER_IN_TRANSIT.value,
            LedgerAccount.currency == currency,
        )
    )

    extra_ids = [w.ledger_account_id for w in wallets]
    if in_transit_account is not None:
        extra_ids.append(in_transit_account.id)
    extra_balances = get_balances_for_accounts(db, extra_ids) if extra_ids else {}
    total_wallet_balance_minor = sum(
        extra_balances.get(w.ledger_account_id, 0) for w in wallets
    )
    pending_in_transit_minor = (
        extra_balances.get(in_transit_account.id, 0)
        if in_transit_account is not None
        else 0
    )

    opening_balance_minor = 0
    total_credits_minor = 0
    total_debits_minor = 0
    rows: list[dict[str, object]] = []

    if salary_account is not None:
        salary_ledger_id = salary_account.ledger_account_id
        prior_postings = list(
            db.scalars(
                select(LedgerPosting)
                .join(
                    LedgerJournalEntry,
                    LedgerJournalEntry.id == LedgerPosting.journal_entry_id,
                )
                .where(
                    LedgerPosting.ledger_account_id == salary_ledger_id,
                    LedgerJournalEntry.created_at < start_dt,
                )
            )
        )
        for p in prior_postings:
            if p.direction == PostingDirection.CREDIT.value:
                opening_balance_minor += p.amount_minor
            else:
                opening_balance_minor -= p.amount_minor

        period_postings = list(
            db.scalars(
                select(LedgerPosting)
                .options(selectinload(LedgerPosting.journal_entry))
                .join(
                    LedgerJournalEntry,
                    LedgerJournalEntry.id == LedgerPosting.journal_entry_id,
                )
                .where(
                    LedgerPosting.ledger_account_id == salary_ledger_id,
                    LedgerJournalEntry.created_at >= start_dt,
                    LedgerJournalEntry.created_at <= end_dt,
                )
                .order_by(
                    LedgerJournalEntry.created_at.asc(),
                    LedgerPosting.id.asc(),
                )
            )
        )

        tx_by_id = {tx.id: tx for tx in _build_user_transactions(db, user)}
        running_balance = opening_balance_minor
        for p in period_postings:
            je = p.journal_entry
            credit_minor = (
                p.amount_minor if p.direction == PostingDirection.CREDIT.value else 0
            )
            debit_minor = (
                p.amount_minor if p.direction == PostingDirection.DEBIT.value else 0
            )
            total_credits_minor += credit_minor
            total_debits_minor += debit_minor
            running_balance += credit_minor - debit_minor
            tx = tx_by_id.get(je.id)
            rows.append(
                {
                    "date": je.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
                    "reference": je.reference,
                    "type": tx.type.value if tx is not None else "ledger_entry",
                    "description": je.description,
                    "counterparty": (
                        tx.counterparty_masked
                        if tx is not None and tx.counterparty_masked
                        else (tx.destination_label if tx is not None else "")
                    ),
                    "credit_minor": credit_minor,
                    "debit_minor": debit_minor,
                    "running_balance_minor": running_balance,
                }
            )

    closing_balance_minor = (
        opening_balance_minor + total_credits_minor - total_debits_minor
    )
    holder_name = f"{user.first_name} {user.last_name}".strip()
    masked_salary_acct = (
        _mask_account_number(salary_account.account_number)
        if salary_account is not None
        else "Not Provisioned"
    )
    period_label = f"{date_from.isoformat()}_to_{date_to.isoformat()}"

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["PaySplit Account Statement"])
        writer.writerow(["Account Holder", holder_name])
        writer.writerow(["Salary Account", masked_salary_acct])
        writer.writerow(["Period", f"{date_from.isoformat()} to {date_to.isoformat()}"])
        writer.writerow(["Currency", currency])
        writer.writerow(
            [
                "Opening Balance",
                opening_balance_minor,
                format_minor_currency(opening_balance_minor, currency),
            ]
        )
        writer.writerow(
            [
                "Total Credits",
                total_credits_minor,
                format_minor_currency(total_credits_minor, currency),
            ]
        )
        writer.writerow(
            [
                "Total Debits",
                total_debits_minor,
                format_minor_currency(total_debits_minor, currency),
            ]
        )
        writer.writerow(
            [
                "Closing Balance",
                closing_balance_minor,
                format_minor_currency(closing_balance_minor, currency),
            ]
        )
        writer.writerow(
            [
                "Current Total Wallet Balance",
                total_wallet_balance_minor,
                format_minor_currency(total_wallet_balance_minor, currency),
            ]
        )
        writer.writerow(
            [
                "Current Pending In-Transit",
                pending_in_transit_minor,
                format_minor_currency(pending_in_transit_minor, currency),
            ]
        )
        writer.writerow([])
        writer.writerow(
            [
                "Date (UTC)",
                "Reference",
                "Type",
                "Description",
                "Counterparty",
                "Credit (Minor)",
                "Credit",
                "Debit (Minor)",
                "Debit",
                "Running Balance (Minor)",
                "Running Balance",
            ]
        )
        for r in rows:
            c_min = int(r["credit_minor"])  # type: ignore[arg-type]
            d_min = int(r["debit_minor"])  # type: ignore[arg-type]
            b_min = int(r["running_balance_minor"])  # type: ignore[arg-type]
            writer.writerow(
                [
                    r["date"],
                    r["reference"],
                    r["type"],
                    r["description"],
                    r["counterparty"],
                    c_min,
                    format_minor_currency(c_min, currency) if c_min else "",
                    d_min,
                    format_minor_currency(d_min, currency) if d_min else "",
                    b_min,
                    format_minor_currency(b_min, currency),
                ]
            )
        return (
            buf.getvalue().encode("utf-8"),
            "text/csv; charset=utf-8",
            f"paysplit-statement-{period_label}.csv",
        )

    lines: list[PdfLine] = [
        PdfLine(f"Account Holder:  {holder_name}"),
        PdfLine(f"Salary Account:  {masked_salary_acct}"),
        PdfLine(f"Period:          {date_from.isoformat()} to {date_to.isoformat()}"),
        PdfLine(f"Currency:        {currency}"),
        PdfLine(""),
        PdfLine("Reconciled Summary", font="F2", size=11, leading=16),
        PdfLine(
            f"Opening Balance:       {format_minor_currency(opening_balance_minor, currency)}"
        ),
        PdfLine(
            f"Total Credits:         {format_minor_currency(total_credits_minor, currency)}"
        ),
        PdfLine(
            f"Total Debits:          {format_minor_currency(total_debits_minor, currency)}"
        ),
        PdfLine(
            f"Closing Balance:       {format_minor_currency(closing_balance_minor, currency)}",
            font="F2",
            size=10,
            leading=16,
        ),
        PdfLine(
            f"Current Wallet Total:  {format_minor_currency(total_wallet_balance_minor, currency)}"
        ),
        PdfLine(
            f"Pending In-Transit:    {format_minor_currency(pending_in_transit_minor, currency)}"
        ),
        PdfLine("-" * 88, size=9),
        PdfLine("Ledger Entries", font="F2", size=11, leading=16),
    ]
    if not rows:
        lines.append(PdfLine("No transactions in this period."))
    else:
        for r in rows:
            c_min = int(r["credit_minor"])  # type: ignore[arg-type]
            d_min = int(r["debit_minor"])  # type: ignore[arg-type]
            b_min = int(r["running_balance_minor"])  # type: ignore[arg-type]
            amt_str = (
                f"+{format_minor_currency(c_min, currency)}"
                if c_min
                else f"-{format_minor_currency(d_min, currency)}"
            )
            bal_str = format_minor_currency(b_min, currency)
            lines.append(
                PdfLine(
                    f"{r['date']} | {r['type']} | {amt_str} | Bal: {bal_str}",
                    size=9,
                    leading=13,
                )
            )
            lines.append(
                PdfLine(
                    f"  Ref: {r['reference']} | {str(r['description'])[:56]}",
                    size=8,
                    leading=12,
                )
            )

    pdf_bytes = build_simple_pdf(
        title="PaySplit Account Statement",
        subtitle=f"Reconciled Ledger Statement ({date_from.isoformat()} to {date_to.isoformat()})",
        lines=lines,
    )
    return (
        pdf_bytes,
        "application/pdf",
        f"paysplit-statement-{period_label}.pdf",
    )
