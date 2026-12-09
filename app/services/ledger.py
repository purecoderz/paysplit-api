"""Pure, vendor-agnostic double-entry ledger service.

Conventions:
- All money amounts are strict Python `int` minor units (e.g. kobo). Floats,
  Decimals, and booleans are rejected.
- Every journal entry is immutable and balanced: SUM(debits) == SUM(credits).
- Balances are always derived from `ledger_postings`, never stored/mutated.
- Customer accounts (`user_salary`, `user_wallet`, `transfer_in_transit`) are
  liability accounts: balance = SUM(credits) - SUM(debits).
- System accounts (`provider_clearing`, `outbound_settlement`, `fee_expense`)
  are asset/clearing/expense accounts: balance = SUM(debits) - SUM(credits).
- All write helpers flush within the caller's DB transaction (no hidden
  `db.commit()`), so callers can compose ledger writes with domain tables
  and audit logs atomically.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple
import uuid

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models.ledger import (
    LIABILITY_ACCOUNT_TYPES,
    SYSTEM_ACCOUNT_TYPES,
    USER_ACCOUNT_TYPES,
    LedgerAccount,
    LedgerAccountType,
    LedgerJournalEntry,
    LedgerPosting,
    PostingDirection,
)

USER_SINGLETON_ACCOUNT_TYPES: frozenset[LedgerAccountType] = frozenset(
    {
        LedgerAccountType.USER_SALARY,
        LedgerAccountType.TRANSFER_IN_TRANSIT,
    }
)


class LedgerError(Exception):
    """Base error for double-entry ledger invariants."""


class InvalidPostingError(LedgerError):
    """Raised when inputs violate posting rules (non-int, <= 0, < 2 lines, etc.)."""


class UnbalancedEntryError(LedgerError):
    """Raised when SUM(debits) != SUM(credits)."""


class CurrencyMismatchError(LedgerError):
    """Raised when a posting account's currency differs from the entry currency."""


class AccountNotFoundError(LedgerError):
    """Raised when a referenced ledger account does not exist."""


class JournalEntryNotFoundError(LedgerError):
    """Raised when a referenced journal entry does not exist."""


class InsufficientFundsError(LedgerError):
    """Raised when a guarded account's balance would drop below zero."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency key is reused with different entry details."""


class AlreadyReversedError(LedgerError):
    """Raised when attempting to reverse a journal entry that was already reversed."""


def _validate_minor_amount(amount_minor: object) -> int:
    # bool is a subclass of int in Python; reject it explicitly.
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise InvalidPostingError(
            f"amount_minor must be an integer minor unit, got {type(amount_minor).__name__}"
        )
    if amount_minor <= 0:
        raise InvalidPostingError(
            f"amount_minor must be positive, got {amount_minor}"
        )
    return amount_minor


def _normalize_currency(currency: str) -> str:
    if not isinstance(currency, str):
        raise InvalidPostingError("currency must be a 3-letter ISO string")
    normalized = currency.strip().upper()
    if len(normalized) != 3 or not normalized.isalpha():
        raise InvalidPostingError(f"Invalid ISO currency code: {currency!r}")
    return normalized


@dataclass(frozen=True, slots=True)
class PostingLine:
    account_id: uuid.UUID
    direction: PostingDirection
    amount_minor: int

    def __post_init__(self) -> None:
        if not isinstance(self.account_id, uuid.UUID):
            raise InvalidPostingError("account_id must be a UUID")
        try:
            coerced = PostingDirection(self.direction)
        except ValueError as exc:
            raise InvalidPostingError(
                f"Invalid posting direction: {self.direction!r}"
            ) from exc
        object.__setattr__(self, "direction", coerced)
        _validate_minor_amount(self.amount_minor)


class PostResult(NamedTuple):
    entry: LedgerJournalEntry
    created: bool


def get_or_create_system_account(
    db: Session,
    *,
    account_type: LedgerAccountType,
    currency: str,
    name: str | None = None,
) -> LedgerAccount:
    """Return the singleton system ledger account for (account_type, currency)."""
    account_type = LedgerAccountType(account_type)
    if account_type not in SYSTEM_ACCOUNT_TYPES:
        raise InvalidPostingError(
            f"{account_type.value!r} is not a system ledger account type"
        )
    norm_currency = _normalize_currency(currency)

    existing = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id.is_(None),
            LedgerAccount.account_type == account_type.value,
            LedgerAccount.currency == norm_currency,
        )
    )
    if existing is not None:
        return existing

    account = LedgerAccount(
        user_id=None,
        account_type=account_type.value,
        currency=norm_currency,
        name=(name or f"{account_type.value}:{norm_currency}").strip(),
    )
    try:
        with db.begin_nested():
            db.add(account)
            db.flush()
        return account
    except IntegrityError:
        existing = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.user_id.is_(None),
                LedgerAccount.account_type == account_type.value,
                LedgerAccount.currency == norm_currency,
            )
        )
        if existing is None:
            raise
        return existing


def create_user_account(
    db: Session,
    *,
    user_id: uuid.UUID,
    account_type: LedgerAccountType,
    currency: str,
    name: str,
) -> LedgerAccount:
    """Create a user-owned ledger account (wallet, salary, or transfer_in_transit)."""
    account_type = LedgerAccountType(account_type)
    if account_type not in USER_ACCOUNT_TYPES:
        raise InvalidPostingError(
            f"{account_type.value!r} is not a user ledger account type"
        )
    norm_currency = _normalize_currency(currency)
    clean_name = name.strip()
    if not clean_name:
        raise InvalidPostingError("Account name cannot be empty")

    account = LedgerAccount(
        user_id=user_id,
        account_type=account_type.value,
        currency=norm_currency,
        name=clean_name,
    )
    db.add(account)
    db.flush()
    return account


def get_or_create_user_singleton_account(
    db: Session,
    *,
    user_id: uuid.UUID,
    account_type: LedgerAccountType,
    currency: str,
    name: str | None = None,
) -> LedgerAccount:
    """Return the user's singleton `user_salary` or `transfer_in_transit` account."""
    account_type = LedgerAccountType(account_type)
    if account_type not in USER_SINGLETON_ACCOUNT_TYPES:
        raise InvalidPostingError(
            f"{account_type.value!r} is not a singleton user ledger account type"
        )
    norm_currency = _normalize_currency(currency)

    existing = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id == user_id,
            LedgerAccount.account_type == account_type.value,
            LedgerAccount.currency == norm_currency,
        )
    )
    if existing is not None:
        return existing

    account = LedgerAccount(
        user_id=user_id,
        account_type=account_type.value,
        currency=norm_currency,
        name=(name or f"{account_type.value}:{norm_currency}").strip(),
    )
    try:
        with db.begin_nested():
            db.add(account)
            db.flush()
        return account
    except IntegrityError:
        existing = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.user_id == user_id,
                LedgerAccount.account_type == account_type.value,
                LedgerAccount.currency == norm_currency,
            )
        )
        if existing is None:
            raise
        return existing


def _compute_normal_balance(
    account_type: str, total_debits: int, total_credits: int
) -> int:
    if LedgerAccountType(account_type) in LIABILITY_ACCOUNT_TYPES:
        return total_credits - total_debits
    return total_debits - total_credits


def get_balances_for_accounts(
    db: Session, account_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Derive current balances (in integer minor units) for a batch of accounts."""
    unique_ids = list(dict.fromkeys(account_ids))
    if not unique_ids:
        return {}

    accounts = db.scalars(
        select(LedgerAccount).where(LedgerAccount.id.in_(unique_ids))
    ).all()
    account_by_id = {acc.id: acc for acc in accounts}
    missing = [aid for aid in unique_ids if aid not in account_by_id]
    if missing:
        raise AccountNotFoundError(f"Ledger account(s) not found: {missing}")

    rows = db.execute(
        select(
            LedgerPosting.ledger_account_id,
            func.coalesce(
                func.sum(
                    case(
                        (
                            LedgerPosting.direction == PostingDirection.DEBIT.value,
                            LedgerPosting.amount_minor,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("debits"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            LedgerPosting.direction == PostingDirection.CREDIT.value,
                            LedgerPosting.amount_minor,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("credits"),
        )
        .where(LedgerPosting.ledger_account_id.in_(unique_ids))
        .group_by(LedgerPosting.ledger_account_id)
    ).all()

    totals = {row.ledger_account_id: (int(row.debits), int(row.credits)) for row in rows}
    return {
        aid: _compute_normal_balance(
            account_by_id[aid].account_type,
            totals.get(aid, (0, 0))[0],
            totals.get(aid, (0, 0))[1],
        )
        for aid in unique_ids
    }


def get_account_balance(db: Session, account_id: uuid.UUID) -> int:
    """Derive the current balance (in integer minor units) for a single account."""
    return get_balances_for_accounts(db, [account_id])[account_id]


def _posting_signature(
    postings: Sequence[PostingLine] | Sequence[LedgerPosting],
) -> Counter[tuple[uuid.UUID, str, int]]:
    items: list[tuple[uuid.UUID, str, int]] = []
    for p in postings:
        if isinstance(p, PostingLine):
            items.append((p.account_id, p.direction.value, p.amount_minor))
        else:
            items.append((p.ledger_account_id, p.direction, int(p.amount_minor)))
    return Counter(items)


def _fetch_entry_by_idempotency_key(
    db: Session, idempotency_key: str
) -> LedgerJournalEntry | None:
    return db.scalar(
        select(LedgerJournalEntry)
        .options(selectinload(LedgerJournalEntry.postings))
        .where(LedgerJournalEntry.idempotency_key == idempotency_key)
    )


def _assert_idempotent_match(
    existing: LedgerJournalEntry,
    *,
    currency: str,
    reverses_journal_entry_id: uuid.UUID | None,
    postings: Sequence[PostingLine],
) -> None:
    if (
        existing.currency != currency
        or existing.reverses_journal_entry_id != reverses_journal_entry_id
        or _posting_signature(existing.postings) != _posting_signature(postings)
    ):
        raise IdempotencyConflictError(
            f"Idempotency key {existing.idempotency_key!r} already used with different entry payload"
        )


def post_transaction(
    db: Session,
    *,
    idempotency_key: str,
    reference: str,
    currency: str,
    description: str,
    postings: Sequence[PostingLine],
    transaction_id: uuid.UUID | None = None,
    reverses_journal_entry_id: uuid.UUID | None = None,
    lock_account_ids: Sequence[uuid.UUID] | None = None,
) -> PostResult:
    """Post an immutable, balanced double-entry journal entry.

    Returns `PostResult(entry, created)` where `created=False` indicates an
    idempotent replay of an existing entry.

    Concurrency, idempotency & overdraft invariants:
    - Re-submitting the same `idempotency_key` with identical postings returns
      `PostResult(existing, created=False)` without double-posting; a mismatched
      payload raises `IdempotencyConflictError`.
    - All involved ledger account rows (plus any extra `lock_account_ids`) are
      locked via `SELECT ... FOR UPDATE` in deterministic ascending UUID order
      before checking balances and inserting postings, preventing double-spends
      and deadlocks under concurrent requests.
    - Under lock, every user liability account (`user_salary`, `user_wallet`,
      `transfer_in_transit`) is automatically guarded against going `< 0`;
      system accounts may carry any balance.
    - Never calls `db.commit()`; the caller commits atomically with domain
      records and audit logs.
    """
    clean_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    clean_ref = reference.strip() if isinstance(reference, str) else ""
    clean_desc = description.strip() if isinstance(description, str) else ""
    if not clean_key:
        raise InvalidPostingError("idempotency_key cannot be empty")
    if not clean_ref:
        raise InvalidPostingError("reference cannot be empty")
    if not clean_desc:
        raise InvalidPostingError("description cannot be empty")

    norm_currency = _normalize_currency(currency)

    if len(postings) < 2:
        raise InvalidPostingError(
            f"A journal entry requires at least 2 postings, got {len(postings)}"
        )

    total_debits = 0
    total_credits = 0
    for line in postings:
        if not isinstance(line, PostingLine):
            raise InvalidPostingError("Each posting must be a PostingLine")
        if line.direction is PostingDirection.DEBIT:
            total_debits += line.amount_minor
        else:
            total_credits += line.amount_minor

    if total_debits != total_credits:
        raise UnbalancedEntryError(
            f"Journal entry is unbalanced: debits ({total_debits}) != credits ({total_credits})"
        )

    # Fast-path idempotency check.
    existing = _fetch_entry_by_idempotency_key(db, clean_key)
    if existing is not None:
        _assert_idempotent_match(
            existing,
            currency=norm_currency,
            reverses_journal_entry_id=reverses_journal_entry_id,
            postings=postings,
        )
        return PostResult(entry=existing, created=False)

    # Lock all involved accounts (plus any caller-supplied lock_account_ids) in
    # deterministic ascending UUID order to prevent deadlocks and race conditions.
    posting_account_ids = {line.account_id for line in postings}
    ids_to_lock = sorted(posting_account_ids | set(lock_account_ids or ()))

    rows = db.scalars(
        select(LedgerAccount)
        .where(LedgerAccount.id.in_(ids_to_lock))
        .order_by(LedgerAccount.id.asc())
        .with_for_update()
    ).all()
    accounts_by_id = {acc.id: acc for acc in rows}

    missing = [aid for aid in ids_to_lock if aid not in accounts_by_id]
    if missing:
        raise AccountNotFoundError(f"Ledger account(s) not found: {missing}")

    # Re-check idempotency after acquiring locks in case a concurrent request
    # committed the same idempotency_key while we waited on FOR UPDATE.
    existing = _fetch_entry_by_idempotency_key(db, clean_key)
    if existing is not None:
        _assert_idempotent_match(
            existing,
            currency=norm_currency,
            reverses_journal_entry_id=reverses_journal_entry_id,
            postings=postings,
        )
        return PostResult(entry=existing, created=False)

    # Under lock, check at-most-once reversal before overdraft checks so a
    # duplicate reversal reports AlreadyReversedError rather than InsufficientFundsError.
    if reverses_journal_entry_id is not None:
        existing_reversal = db.scalar(
            select(LedgerJournalEntry.id).where(
                LedgerJournalEntry.reverses_journal_entry_id
                == reverses_journal_entry_id
            )
        )
        if existing_reversal is not None:
            raise AlreadyReversedError(
                f"Journal entry {reverses_journal_entry_id} has already been reversed by {existing_reversal}"
            )

    for line in postings:
        acc = accounts_by_id[line.account_id]
        if acc.currency != norm_currency:
            raise CurrencyMismatchError(
                f"Account {acc.id} currency ({acc.currency}) does not match entry currency ({norm_currency})"
            )

    # Under lock, user liability accounts cannot go below 0; system accounts may.
    user_account_ids = sorted(
        aid
        for aid in posting_account_ids
        if LedgerAccountType(accounts_by_id[aid].account_type) in USER_ACCOUNT_TYPES
    )
    if user_account_ids:
        current_balances = get_balances_for_accounts(db, user_account_ids)
        deltas: dict[uuid.UUID, int] = {aid: 0 for aid in user_account_ids}
        for line in postings:
            if line.account_id not in deltas:
                continue
            if line.direction is PostingDirection.CREDIT:
                deltas[line.account_id] += line.amount_minor
            else:
                deltas[line.account_id] -= line.amount_minor

        for aid in user_account_ids:
            projected = current_balances[aid] + deltas[aid]
            if projected < 0:
                raise InsufficientFundsError(
                    f"Account {aid} has insufficient funds: available={current_balances[aid]}, delta={deltas[aid]}"
                )

    entry = LedgerJournalEntry(
        idempotency_key=clean_key,
        reference=clean_ref,
        transaction_id=transaction_id,
        reverses_journal_entry_id=reverses_journal_entry_id,
        description=clean_desc,
        currency=norm_currency,
    )
    posting_rows = [
        LedgerPosting(
            journal_entry=entry,
            ledger_account_id=line.account_id,
            direction=line.direction.value,
            amount_minor=line.amount_minor,
        )
        for line in postings
    ]

    try:
        with db.begin_nested():
            db.add(entry)
            db.add_all(posting_rows)
            db.flush()
    except IntegrityError as exc:
        # Handle concurrent idempotency race or duplicate reversal cleanly.
        raced = _fetch_entry_by_idempotency_key(db, clean_key)
        if raced is not None:
            _assert_idempotent_match(
                raced,
                currency=norm_currency,
                reverses_journal_entry_id=reverses_journal_entry_id,
                postings=postings,
            )
            return PostResult(entry=raced, created=False)

        if reverses_journal_entry_id is not None:
            existing_reversal = db.scalar(
                select(LedgerJournalEntry.id).where(
                    LedgerJournalEntry.reverses_journal_entry_id
                    == reverses_journal_entry_id
                )
            )
            if existing_reversal is not None:
                raise AlreadyReversedError(
                    f"Journal entry {reverses_journal_entry_id} has already been reversed by {existing_reversal}"
                ) from exc

        raise

    return PostResult(entry=entry, created=True)


def reverse_transaction(
    db: Session,
    *,
    original_entry_id: uuid.UUID,
    idempotency_key: str,
    reference: str,
    description: str,
    transaction_id: uuid.UUID | None = None,
) -> PostResult:
    """Append an immutable compensating journal entry inverting an earlier entry.

    Guaranteed at-most-once per original entry by the partial unique index
    `uq_ledger_journal_entries_reverses_id` even if two callers race with
    different idempotency keys.
    """
    original = db.scalar(
        select(LedgerJournalEntry)
        .options(selectinload(LedgerJournalEntry.postings))
        .where(LedgerJournalEntry.id == original_entry_id)
    )
    if original is None:
        raise JournalEntryNotFoundError(
            f"Journal entry {original_entry_id} not found"
        )

    inverted_lines = [
        PostingLine(
            account_id=p.ledger_account_id,
            direction=(
                PostingDirection.CREDIT
                if p.direction == PostingDirection.DEBIT.value
                else PostingDirection.DEBIT
            ),
            amount_minor=int(p.amount_minor),
        )
        for p in original.postings
    ]

    return post_transaction(
        db,
        idempotency_key=idempotency_key,
        reference=reference,
        currency=original.currency,
        description=description,
        postings=inverted_lines,
        transaction_id=transaction_id,
        reverses_journal_entry_id=original.id,
    )
