import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.ledger import (
    LedgerAccount,
    LedgerAccountType,
    LedgerJournalEntry,
    LedgerPosting,
    PostingDirection,
)
from app.models.user import User
from app.services.ledger import (
    AccountNotFoundError,
    AlreadyReversedError,
    CurrencyMismatchError,
    IdempotencyConflictError,
    InsufficientFundsError,
    InvalidPostingError,
    PostingLine,
    UnbalancedEntryError,
    create_user_account,
    get_account_balance,
    get_balances_for_accounts,
    get_or_create_system_account,
    get_or_create_user_singleton_account,
    post_transaction,
    reverse_transaction,
)
from app.tests.conftest import TestingSessionLocal


def _make_user(db: Session, email: str = "ledger-user@example.com") -> User:
    user = User(
        email=email,
        hashed_password="not-a-real-hash-used-for-ledger-tests",
        first_name="Ada",
        last_name="Lovelace",
    )
    db.add(user)
    db.flush()
    return user


# ---------------------------------------------------------------------------
# Account creation & DB constraints
# ---------------------------------------------------------------------------


def test_account_singletons_and_multiple_wallets(db: Session) -> None:
    user = _make_user(db)

    clearing_1 = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="ngn"
    )
    clearing_2 = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    assert clearing_1.id == clearing_2.id
    assert clearing_1.currency == "NGN"
    assert clearing_1.user_id is None

    salary_1 = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    salary_2 = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    assert salary_1.id == salary_2.id

    # Users can have multiple wallet accounts in the same currency.
    w1 = create_user_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.USER_WALLET,
        currency="NGN",
        name="Rent",
    )
    w2 = create_user_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.USER_WALLET,
        currency="NGN",
        name="Emergency",
    )
    assert w1.id != w2.id
    db.commit()


def test_account_owner_matches_type_check_constraint(db: Session) -> None:
    user = _make_user(db)
    db.commit()

    # System account with a user_id must be rejected by Postgres CHECK.
    db.add(
        LedgerAccount(
            user_id=user.id,
            account_type=LedgerAccountType.PROVIDER_CLEARING.value,
            currency="NGN",
            name="Invalid system account",
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # User account with user_id=None must be rejected by Postgres CHECK.
    db.add(
        LedgerAccount(
            user_id=None,
            account_type=LedgerAccountType.USER_WALLET.value,
            currency="NGN",
            name="Orphan wallet",
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# ---------------------------------------------------------------------------
# Derived balances across all docs/03 §4 financial flows
# ---------------------------------------------------------------------------


def test_full_salary_split_and_escrow_lifecycle(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    in_transit = get_or_create_user_singleton_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.TRANSFER_IN_TRANSIT,
        currency="NGN",
    )
    rent_wallet = create_user_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.USER_WALLET,
        currency="NGN",
        name="Rent Wallet",
    )

    # 1. Confirmed salary pay-in (+600,000 kobo)
    post_transaction(
        db,
        idempotency_key="payin-1",
        reference="PAYIN-001",
        currency="NGN",
        description="Confirmed salary inflow",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 600_000),
            PostingLine(salary.id, PostingDirection.CREDIT, 600_000),
        ],
    )
    assert get_account_balance(db, salary.id) == 600_000
    assert get_account_balance(db, clearing.id) == 600_000

    # 2. Split -> Internal wallet allocation (200,000 kobo)
    post_transaction(
        db,
        idempotency_key="split-wallet-1",
        reference="SPLIT-W-001",
        currency="NGN",
        description="Allocate to Rent Wallet",
        postings=[
            PostingLine(salary.id, PostingDirection.DEBIT, 200_000),
            PostingLine(rent_wallet.id, PostingDirection.CREDIT, 200_000),
        ],
    )
    assert get_account_balance(db, salary.id) == 400_000
    assert get_account_balance(db, rent_wallet.id) == 200_000

    # 3. Move Wallet -> Salary Account (50,000 kobo)
    post_transaction(
        db,
        idempotency_key="wallet-to-salary-1",
        reference="MOVE-001",
        currency="NGN",
        description="Move funds back to salary account",
        postings=[
            PostingLine(rent_wallet.id, PostingDirection.DEBIT, 50_000),
            PostingLine(salary.id, PostingDirection.CREDIT, 50_000),
        ],
    )
    assert get_account_balance(db, rent_wallet.id) == 150_000
    assert get_account_balance(db, salary.id) == 450_000

    # 4a. External beneficiary transfer initiated (100,000 kobo reserved in transit)
    post_transaction(
        db,
        idempotency_key="xfer-init-1",
        reference="XFER-INIT-001",
        currency="NGN",
        description="Reserve funds for beneficiary transfer 1",
        postings=[
            PostingLine(salary.id, PostingDirection.DEBIT, 100_000),
            PostingLine(in_transit.id, PostingDirection.CREDIT, 100_000),
        ],
    )
    assert get_account_balance(db, salary.id) == 350_000
    assert get_account_balance(db, in_transit.id) == 100_000

    # 4b. External beneficiary transfer confirmed (clears in_transit against provider_clearing)
    post_transaction(
        db,
        idempotency_key="xfer-confirm-1",
        reference="XFER-CONF-001",
        currency="NGN",
        description="Confirm beneficiary transfer 1",
        postings=[
            PostingLine(in_transit.id, PostingDirection.DEBIT, 100_000),
            PostingLine(clearing.id, PostingDirection.CREDIT, 100_000),
        ],
    )
    assert get_account_balance(db, in_transit.id) == 0
    assert get_account_balance(db, clearing.id) == 500_000

    # 4c. Second transfer initiated (75,000) then definitively fails -> reversed cleanly
    reserve_2, reserve_2_created = post_transaction(
        db,
        idempotency_key="xfer-init-2",
        reference="XFER-INIT-002",
        currency="NGN",
        description="Reserve funds for beneficiary transfer 2",
        postings=[
            PostingLine(salary.id, PostingDirection.DEBIT, 75_000),
            PostingLine(in_transit.id, PostingDirection.CREDIT, 75_000),
        ],
    )
    assert reserve_2_created is True
    assert get_account_balance(db, salary.id) == 275_000
    assert get_account_balance(db, in_transit.id) == 75_000

    reversal, rev_created = reverse_transaction(
        db,
        original_entry_id=reserve_2.id,
        idempotency_key="xfer-rev-2",
        reference="XFER-REV-002",
        description="Reverse failed beneficiary transfer 2",
    )
    assert rev_created is True
    assert reversal.reverses_journal_entry_id == reserve_2.id
    db.commit()

    balances = get_balances_for_accounts(
        db, [salary.id, rent_wallet.id, in_transit.id, clearing.id]
    )
    assert balances == {
        salary.id: 350_000,
        rent_wallet.id: 150_000,
        in_transit.id: 0,
        clearing.id: 500_000,
    }


def test_biginteger_amounts_above_32bit_limit(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )

    # ₦50,000,000.00 = 5,000,000,000 kobo (> 2^31 - 1)
    amount = 5_000_000_000
    post_transaction(
        db,
        idempotency_key="big-payin",
        reference="BIG-001",
        currency="NGN",
        description="Large Tier-2 inflow",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, amount),
            PostingLine(salary.id, PostingDirection.CREDIT, amount),
        ],
    )
    db.commit()
    assert get_account_balance(db, salary.id) == amount


# ---------------------------------------------------------------------------
# Service validation & DB-level invariants
# ---------------------------------------------------------------------------


def test_service_rejects_invalid_and_unbalanced_postings(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary_ngn = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    salary_usd = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="USD"
    )

    # Float, bool, zero, negative all rejected at PostingLine construction.
    with pytest.raises(InvalidPostingError):
        PostingLine(salary_ngn.id, PostingDirection.CREDIT, 100.0)  # type: ignore[arg-type]
    with pytest.raises(InvalidPostingError):
        PostingLine(salary_ngn.id, PostingDirection.CREDIT, True)
    with pytest.raises(InvalidPostingError):
        PostingLine(salary_ngn.id, PostingDirection.CREDIT, 0)
    with pytest.raises(InvalidPostingError):
        PostingLine(salary_ngn.id, PostingDirection.CREDIT, -500)

    # Fewer than 2 postings rejected.
    with pytest.raises(InvalidPostingError):
        post_transaction(
            db,
            idempotency_key="one-leg",
            reference="ONE-1",
            currency="NGN",
            description="Single posting",
            postings=[PostingLine(salary_ngn.id, PostingDirection.CREDIT, 1000)],
        )

    # Unbalanced entry rejected.
    with pytest.raises(UnbalancedEntryError):
        post_transaction(
            db,
            idempotency_key="unbalanced-1",
            reference="UNBAL-1",
            currency="NGN",
            description="Unbalanced",
            postings=[
                PostingLine(clearing.id, PostingDirection.DEBIT, 1000),
                PostingLine(salary_ngn.id, PostingDirection.CREDIT, 999),
            ],
        )

    # Currency mismatch rejected.
    with pytest.raises(CurrencyMismatchError):
        post_transaction(
            db,
            idempotency_key="fx-mismatch",
            reference="FX-1",
            currency="NGN",
            description="Cross-currency mismatch",
            postings=[
                PostingLine(clearing.id, PostingDirection.DEBIT, 1000),
                PostingLine(salary_usd.id, PostingDirection.CREDIT, 1000),
            ],
        )

    # Unknown account rejected.
    with pytest.raises(AccountNotFoundError):
        post_transaction(
            db,
            idempotency_key="missing-acct",
            reference="MISS-1",
            currency="NGN",
            description="Unknown account",
            postings=[
                PostingLine(clearing.id, PostingDirection.DEBIT, 1000),
                PostingLine(uuid.uuid4(), PostingDirection.CREDIT, 1000),
            ],
        )

    # Automatic overdraft guard for user accounts (no opt-in flag required).
    with pytest.raises(InsufficientFundsError):
        post_transaction(
            db,
            idempotency_key="overdraft",
            reference="OD-1",
            currency="NGN",
            description="Overdraft attempt",
            postings=[
                PostingLine(salary_ngn.id, PostingDirection.DEBIT, 1000),
                PostingLine(clearing.id, PostingDirection.CREDIT, 1000),
            ],
        )

    # System accounts MAY go negative (e.g. outbound_settlement credited on payout).
    outbound = get_or_create_system_account(
        db, account_type=LedgerAccountType.OUTBOUND_SETTLEMENT, currency="NGN"
    )
    post_transaction(
        db,
        idempotency_key="sys-neg-ok",
        reference="SYS-NEG-1",
        currency="NGN",
        description="System account allowed negative normal balance",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 500),
            PostingLine(outbound.id, PostingDirection.CREDIT, 500),
        ],
    )
    assert get_account_balance(db, outbound.id) == -500


def test_db_triggers_reject_unbalanced_and_single_leg_raw_sql(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    db.commit()

    # Raw SQL unbalanced entry must fail at COMMIT due to deferred constraint trigger.
    entry_id = uuid.uuid4()
    db.add(
        LedgerJournalEntry(
            id=entry_id,
            idempotency_key="raw-unbal",
            reference="RAW-UNBAL-1",
            description="Raw unbalanced",
            currency="NGN",
        )
    )
    db.add_all(
        [
            LedgerPosting(
                journal_entry_id=entry_id,
                ledger_account_id=clearing.id,
                direction=PostingDirection.DEBIT.value,
                amount_minor=10_000,
            ),
            LedgerPosting(
                journal_entry_id=entry_id,
                ledger_account_id=salary.id,
                direction=PostingDirection.CREDIT.value,
                amount_minor=9_000,
            ),
        ]
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # Raw SQL journal entry with 0 postings must also fail at COMMIT.
    db.add(
        LedgerJournalEntry(
            id=uuid.uuid4(),
            idempotency_key="raw-empty",
            reference="RAW-EMPTY-1",
            description="No postings",
            currency="NGN",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_db_triggers_enforce_immutability(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    entry, created = post_transaction(
        db,
        idempotency_key="immut-1",
        reference="IMMUT-001",
        currency="NGN",
        description="Immutable entry",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 50_000),
            PostingLine(salary.id, PostingDirection.CREDIT, 50_000),
        ],
    )
    assert created is True
    db.commit()
    posting_id = entry.postings[0].id

    # UPDATE on ledger_journal_entries forbidden
    with pytest.raises(IntegrityError):
        db.execute(
            text("UPDATE ledger_journal_entries SET description = 'tampered' WHERE id = :id"),
            {"id": entry.id},
        )
    db.rollback()

    # DELETE on ledger_journal_entries forbidden
    with pytest.raises(IntegrityError):
        db.execute(
            text("DELETE FROM ledger_journal_entries WHERE id = :id"),
            {"id": entry.id},
        )
    db.rollback()

    # UPDATE on ledger_postings forbidden
    with pytest.raises(IntegrityError):
        db.execute(
            text("UPDATE ledger_postings SET amount_minor = 1 WHERE id = :id"),
            {"id": posting_id},
        )
    db.rollback()

    # DELETE on ledger_postings forbidden
    with pytest.raises(IntegrityError):
        db.execute(
            text("DELETE FROM ledger_postings WHERE id = :id"),
            {"id": posting_id},
        )
    db.rollback()

    # Balance remains intact after all tamper attempts.
    assert get_account_balance(db, salary.id) == 50_000


# ---------------------------------------------------------------------------
# Idempotency & at-most-once reversal
# ---------------------------------------------------------------------------


def test_idempotent_replay_and_conflict_detection(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )

    lines = [
        PostingLine(clearing.id, PostingDirection.DEBIT, 120_000),
        PostingLine(salary.id, PostingDirection.CREDIT, 120_000),
    ]
    first, first_created = post_transaction(
        db,
        idempotency_key="idem-payin-1",
        reference="IDEM-001",
        currency="NGN",
        description="Salary pay-in",
        postings=lines,
    )
    assert first_created is True
    db.commit()

    # Exact replay returns the same entry with created=False without double-crediting.
    replay, replay_created = post_transaction(
        db,
        idempotency_key="idem-payin-1",
        reference="IDEM-001",
        currency="NGN",
        description="Salary pay-in",
        postings=lines,
    )
    assert replay_created is False
    assert replay.id == first.id
    assert get_account_balance(db, salary.id) == 120_000

    # Same idempotency_key with a different amount raises IdempotencyConflictError.
    with pytest.raises(IdempotencyConflictError):
        post_transaction(
            db,
            idempotency_key="idem-payin-1",
            reference="IDEM-001",
            currency="NGN",
            description="Salary pay-in",
            postings=[
                PostingLine(clearing.id, PostingDirection.DEBIT, 999_000),
                PostingLine(salary.id, PostingDirection.CREDIT, 999_000),
            ],
        )


def test_at_most_once_reversal_even_with_different_idempotency_keys(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    in_transit = get_or_create_user_singleton_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.TRANSFER_IN_TRANSIT,
        currency="NGN",
    )

    post_transaction(
        db,
        idempotency_key="seed-salary",
        reference="SEED-001",
        currency="NGN",
        description="Seed",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 100_000),
            PostingLine(salary.id, PostingDirection.CREDIT, 100_000),
        ],
    )
    reserve, _ = post_transaction(
        db,
        idempotency_key="reserve-1",
        reference="RES-001",
        currency="NGN",
        description="Reserve transfer",
        postings=[
            PostingLine(salary.id, PostingDirection.DEBIT, 40_000),
            PostingLine(in_transit.id, PostingDirection.CREDIT, 40_000),
        ],
    )
    db.commit()

    rev_1, rev_1_created = reverse_transaction(
        db,
        original_entry_id=reserve.id,
        idempotency_key="webhook-rev-1",
        reference="REV-WH-001",
        description="Webhook reversal",
    )
    assert rev_1_created is True
    db.commit()

    # Same idempotency key is an idempotent replay (created=False).
    rev_replay, rev_replay_created = reverse_transaction(
        db,
        original_entry_id=reserve.id,
        idempotency_key="webhook-rev-1",
        reference="REV-WH-001",
        description="Webhook reversal",
    )
    assert rev_replay_created is False
    assert rev_replay.id == rev_1.id

    # Different idempotency key (e.g. reconcile job racing webhook) MUST be rejected.
    with pytest.raises(AlreadyReversedError):
        reverse_transaction(
            db,
            original_entry_id=reserve.id,
            idempotency_key="reconcile-rev-1",
            reference="REV-REC-001",
            description="Reconcile reversal",
        )

    assert get_account_balance(db, salary.id) == 100_000
    assert get_account_balance(db, in_transit.id) == 0


# ---------------------------------------------------------------------------
# Concurrency safety (real multi-threaded Postgres FOR UPDATE serialization)
# ---------------------------------------------------------------------------


def test_concurrent_debits_serialize_without_double_spend(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    wallet = create_user_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.USER_WALLET,
        currency="NGN",
        name="Savings",
    )
    post_transaction(
        db,
        idempotency_key="conc-seed",
        reference="CONC-SEED",
        currency="NGN",
        description="Seed 100k",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 100_000),
            PostingLine(salary.id, PostingDirection.CREDIT, 100_000),
        ],
    )
    salary_id = salary.id
    wallet_id = wallet.id
    db.commit()

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        session = TestingSessionLocal()
        try:
            barrier.wait(timeout=5)
            post_transaction(
                session,
                idempotency_key=f"conc-debit-{idx}",
                reference=f"CONC-DEBIT-{idx}",
                currency="NGN",
                description=f"Concurrent debit {idx}",
                postings=[
                    PostingLine(salary_id, PostingDirection.DEBIT, 80_000),
                    PostingLine(wallet_id, PostingDirection.CREDIT, 80_000),
                ],
            )
            session.commit()
            with lock:
                results.append("ok")
        except InsufficientFundsError:
            session.rollback()
            with lock:
                results.append("insufficient_funds")
        finally:
            session.close()

    t1 = threading.Thread(target=worker, args=(1,))
    t2 = threading.Thread(target=worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(results) == ["insufficient_funds", "ok"]
    assert get_account_balance(db, salary_id) == 20_000
    assert get_account_balance(db, wallet_id) == 80_000


def test_concurrent_reversals_with_different_keys_allow_only_one(db: Session) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    in_transit = get_or_create_user_singleton_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.TRANSFER_IN_TRANSIT,
        currency="NGN",
    )
    post_transaction(
        db,
        idempotency_key="conc-rev-seed",
        reference="CONC-REV-SEED",
        currency="NGN",
        description="Seed",
        postings=[
            PostingLine(clearing.id, PostingDirection.DEBIT, 100_000),
            PostingLine(salary.id, PostingDirection.CREDIT, 100_000),
        ],
    )
    reserve, _ = post_transaction(
        db,
        idempotency_key="conc-rev-orig",
        reference="CONC-REV-ORIG",
        currency="NGN",
        description="Reserve",
        postings=[
            PostingLine(salary.id, PostingDirection.DEBIT, 60_000),
            PostingLine(in_transit.id, PostingDirection.CREDIT, 60_000),
        ],
    )
    salary_id = salary.id
    in_transit_id = in_transit.id
    reserve_id = reserve.id
    db.commit()

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker(source: str) -> None:
        session = TestingSessionLocal()
        try:
            barrier.wait(timeout=5)
            reverse_transaction(
                session,
                original_entry_id=reserve_id,
                idempotency_key=f"{source}-rev",
                reference=f"REF-{source}",
                description=f"Reversal from {source}",
            )
            session.commit()
            with lock:
                results.append("ok")
        except AlreadyReversedError:
            session.rollback()
            with lock:
                results.append("already_reversed")
        finally:
            session.close()

    t1 = threading.Thread(target=worker, args=("webhook",))
    t2 = threading.Thread(target=worker, args=("reconcile",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(results) == ["already_reversed", "ok"]
    assert get_account_balance(db, salary_id) == 100_000
    assert get_account_balance(db, in_transit_id) == 0


def test_concurrent_duplicate_idempotency_key_creates_only_one_entry(
    db: Session,
) -> None:
    user = _make_user(db)
    clearing = get_or_create_system_account(
        db, account_type=LedgerAccountType.PROVIDER_CLEARING, currency="NGN"
    )
    salary = get_or_create_user_singleton_account(
        db, user_id=user.id, account_type=LedgerAccountType.USER_SALARY, currency="NGN"
    )
    clearing_id = clearing.id
    salary_id = salary.id
    db.commit()

    barrier = threading.Barrier(2)
    outcomes: list[tuple[uuid.UUID, bool]] = []
    lock = threading.Lock()

    def worker() -> None:
        session = TestingSessionLocal()
        try:
            barrier.wait(timeout=5)
            entry, created = post_transaction(
                session,
                idempotency_key="conc-idem-same-key",
                reference="CONC-IDEM-001",
                currency="NGN",
                description="Concurrent duplicate pay-in",
                postings=[
                    PostingLine(clearing_id, PostingDirection.DEBIT, 250_000),
                    PostingLine(salary_id, PostingDirection.CREDIT, 250_000),
                ],
            )
            entry_id = entry.id
            session.commit()
            with lock:
                outcomes.append((entry_id, created))
        finally:
            session.close()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(outcomes) == 2
    assert outcomes[0][0] == outcomes[1][0]
    assert sorted(created for _, created in outcomes) == [False, True]
    assert get_account_balance(db, salary_id) == 250_000
