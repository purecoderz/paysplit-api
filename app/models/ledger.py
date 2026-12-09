import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DDL,
    DateTime,
    ForeignKey,
    Index,
    String,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.database import Base
from app.core.db_utils import in_values


class LedgerAccountType(StrEnum):
    PROVIDER_CLEARING = "provider_clearing"
    OUTBOUND_SETTLEMENT = "outbound_settlement"
    FEE_EXPENSE = "fee_expense"
    USER_SALARY = "user_salary"
    USER_WALLET = "user_wallet"
    TRANSFER_IN_TRANSIT = "transfer_in_transit"


SYSTEM_ACCOUNT_TYPES: frozenset[LedgerAccountType] = frozenset(
    {
        LedgerAccountType.PROVIDER_CLEARING,
        LedgerAccountType.OUTBOUND_SETTLEMENT,
        LedgerAccountType.FEE_EXPENSE,
    }
)

USER_ACCOUNT_TYPES: frozenset[LedgerAccountType] = frozenset(
    {
        LedgerAccountType.USER_SALARY,
        LedgerAccountType.USER_WALLET,
        LedgerAccountType.TRANSFER_IN_TRANSIT,
    }
)

# Customer liability accounts on PaySplit's books:
# credit increases the user's balance, debit decreases it.
LIABILITY_ACCOUNT_TYPES: frozenset[LedgerAccountType] = USER_ACCOUNT_TYPES


class PostingDirection(StrEnum):
    DEBIT = "debit"
    CREDIT = "credit"


class LedgerAccount(Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        CheckConstraint(
            in_values("account_type", LedgerAccountType),
            name="ck_ledger_accounts_account_type_valid",
        ),
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_ledger_accounts_currency_iso3",
        ),
        CheckConstraint(
            "(account_type IN ('provider_clearing', 'outbound_settlement', 'fee_expense') "
            "AND user_id IS NULL) "
            "OR "
            "(account_type IN ('user_salary', 'user_wallet', 'transfer_in_transit') "
            "AND user_id IS NOT NULL)",
            name="ck_ledger_accounts_owner_matches_type",
        ),
        Index("ix_ledger_accounts_user_id", "user_id"),
        Index(
            "uq_ledger_accounts_system_type_currency",
            "account_type",
            "currency",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
        ),
        Index(
            "uq_ledger_accounts_user_singleton_currency",
            "user_id",
            "account_type",
            "currency",
            unique=True,
            postgresql_where=text(
                "account_type IN ('user_salary', 'transfer_in_transit')"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # NULL for system accounts; RESTRICT prevents silently dropping financial accounts.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )

    @validates("currency")
    def _normalize_currency(self, _key: str, value: str) -> str:
        return value.strip().upper()


class LedgerJournalEntry(Base):
    __tablename__ = "ledger_journal_entries"
    __table_args__ = (
        CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_ledger_journal_entries_currency_iso3",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_ledger_journal_entries_idempotency_nonempty",
        ),
        CheckConstraint(
            "length(trim(reference)) > 0",
            name="ck_ledger_journal_entries_reference_nonempty",
        ),
        CheckConstraint(
            "reverses_journal_entry_id IS NULL OR reverses_journal_entry_id <> id",
            name="ck_ledger_journal_entries_no_self_reversal",
        ),
        Index(
            "uq_ledger_journal_entries_reverses_id",
            "reverses_journal_entry_id",
            unique=True,
            postgresql_where=text("reverses_journal_entry_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    reference: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    # Nullable link populated once the transactions table is introduced.
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), index=True, nullable=True
    )
    # Optional pointer to the original entry this compensating entry reverses.
    # Partial unique index guarantees any journal entry can be reversed at most once.
    reverses_journal_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        nullable=True,
    )
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        index=True,
        nullable=False,
    )

    postings: Mapped[list["LedgerPosting"]] = relationship(
        back_populates="journal_entry",
        passive_deletes=True,
    )

    @validates("currency")
    def _normalize_currency(self, _key: str, value: str) -> str:
        return value.strip().upper()


class LedgerPosting(Base):
    __tablename__ = "ledger_postings"
    __table_args__ = (
        CheckConstraint(
            in_values("direction", PostingDirection),
            name="ck_ledger_postings_direction_valid",
        ),
        CheckConstraint(
            "amount_minor > 0",
            name="ck_ledger_postings_amount_pos",
        ),
        Index(
            "ix_ledger_postings_account_created_at",
            "ledger_account_id",
            "created_at",
        ),
        Index(
            "ix_ledger_postings_journal_entry_id",
            "journal_entry_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    journal_entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ledger_journal_entries.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ledger_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )

    journal_entry: Mapped["LedgerJournalEntry"] = relationship(
        back_populates="postings"
    )
    account: Mapped["LedgerAccount"] = relationship()


_LEDGER_TRIGGERS_DDL = DDL(
    """
    CREATE OR REPLACE FUNCTION prevent_ledger_mutation()
    RETURNS TRIGGER AS $$
    BEGIN
        RAISE EXCEPTION 'Ledger table %% is immutable; %% is forbidden', TG_TABLE_NAME, TG_OP
            USING ERRCODE = 'check_violation';
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_ledger_journal_entries_immutable ON ledger_journal_entries;
    CREATE TRIGGER trg_ledger_journal_entries_immutable
    BEFORE UPDATE OR DELETE ON ledger_journal_entries
    FOR EACH ROW EXECUTE FUNCTION prevent_ledger_mutation();

    DROP TRIGGER IF EXISTS trg_ledger_postings_immutable ON ledger_postings;
    CREATE TRIGGER trg_ledger_postings_immutable
    BEFORE UPDATE OR DELETE ON ledger_postings
    FOR EACH ROW EXECUTE FUNCTION prevent_ledger_mutation();

    CREATE OR REPLACE FUNCTION verify_journal_entry_balanced()
    RETURNS TRIGGER AS $$
    DECLARE
        v_entry_id UUID;
        v_currency VARCHAR(3);
        v_posting_count BIGINT;
        v_total_debits BIGINT;
        v_total_credits BIGINT;
        v_currency_mismatches BIGINT;
    BEGIN
        IF TG_TABLE_NAME = 'ledger_journal_entries' THEN
            v_entry_id := NEW.id;
        ELSE
            v_entry_id := NEW.journal_entry_id;
        END IF;

        SELECT currency INTO v_currency
        FROM ledger_journal_entries
        WHERE id = v_entry_id;

        SELECT
            COUNT(*),
            COALESCE(SUM(CASE WHEN p.direction = 'debit' THEN p.amount_minor ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN p.direction = 'credit' THEN p.amount_minor ELSE 0 END), 0),
            COUNT(*) FILTER (WHERE a.currency <> v_currency)
        INTO
            v_posting_count,
            v_total_debits,
            v_total_credits,
            v_currency_mismatches
        FROM ledger_postings p
        JOIN ledger_accounts a ON a.id = p.ledger_account_id
        WHERE p.journal_entry_id = v_entry_id;

        IF v_posting_count < 2 THEN
            RAISE EXCEPTION 'Journal entry %% must have at least 2 postings (got %%)',
                v_entry_id, v_posting_count
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_currency_mismatches > 0 THEN
            RAISE EXCEPTION 'Journal entry %% has postings whose account currency does not match %%',
                v_entry_id, v_currency
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_total_debits <> v_total_credits THEN
            RAISE EXCEPTION 'Journal entry %% is unbalanced: debits (%%) <> credits (%%)',
                v_entry_id, v_total_debits, v_total_credits
                USING ERRCODE = 'check_violation';
        END IF;

        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_ledger_journal_entries_balanced ON ledger_journal_entries;
    CREATE CONSTRAINT TRIGGER trg_ledger_journal_entries_balanced
    AFTER INSERT ON ledger_journal_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION verify_journal_entry_balanced();

    DROP TRIGGER IF EXISTS trg_ledger_postings_balanced ON ledger_postings;
    CREATE CONSTRAINT TRIGGER trg_ledger_postings_balanced
    AFTER INSERT ON ledger_postings
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION verify_journal_entry_balanced();
    """
)

event.listen(
    LedgerPosting.__table__,
    "after_create",
    _LEDGER_TRIGGERS_DDL.execute_if(dialect="postgresql"),
)

