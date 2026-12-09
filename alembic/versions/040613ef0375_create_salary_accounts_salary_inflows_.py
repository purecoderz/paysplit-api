"""create salary_accounts salary_inflows and webhook_events tables

Revision ID: 040613ef0375
Revises: e0a7a61252ac
Create Date: 2026-12-09 10:12:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "040613ef0375"
down_revision: Union[str, Sequence[str], None] = "e0a7a61252ac"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "salary_accounts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_customer_id", sa.String(length=128), nullable=False),
        sa.Column("provider_account_id", sa.String(length=128), nullable=False),
        sa.Column("account_number", sa.String(length=20), nullable=False),
        sa.Column("account_name", sa.String(length=150), nullable=False),
        sa.Column("bank_name", sa.String(length=120), nullable=False),
        sa.Column("bank_code", sa.String(length=32), nullable=False),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default=sa.text("'NGN'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column("ledger_account_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_salary_accounts_provider_nonempty",
        ),
        sa.CheckConstraint(
            "length(trim(account_number)) > 0",
            name="ck_salary_accounts_account_number_nonempty",
        ),
        sa.CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_salary_accounts_currency_iso3",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'failed')",
            name="ck_salary_accounts_status_valid",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["ledger_account_id"], ["ledger_accounts.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
        sa.UniqueConstraint("ledger_account_id"),
        sa.UniqueConstraint(
            "provider",
            "account_number",
            name="uq_salary_accounts_provider_account_number",
        ),
    )

    op.create_table(
        "salary_inflows",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("salary_account_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_reference", sa.String(length=128), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column(
            "allocated_amount_minor",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "fee_minor",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("pay_cycle", sa.String(length=7), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'confirmed'"),
            nullable=False,
        ),
        sa.Column(
            "is_admin_test",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("journal_entry_id", sa.UUID(), nullable=False),
        sa.Column(
            "confirmed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_salary_inflows_provider_nonempty",
        ),
        sa.CheckConstraint(
            "length(trim(provider_reference)) > 0",
            name="ck_salary_inflows_provider_ref_nonempty",
        ),
        sa.CheckConstraint(
            "amount_minor > 0",
            name="ck_salary_inflows_amount_pos",
        ),
        sa.CheckConstraint(
            "allocated_amount_minor >= 0 AND allocated_amount_minor <= amount_minor",
            name="ck_salary_inflows_allocated_bounds",
        ),
        sa.CheckConstraint(
            "fee_minor >= 0",
            name="ck_salary_inflows_fee_nonneg",
        ),
        sa.CheckConstraint(
            "currency = upper(currency) AND length(currency) = 3",
            name="ck_salary_inflows_currency_iso3",
        ),
        sa.CheckConstraint(
            "pay_cycle ~ '^[0-9]{4}-[0-9]{2}$'",
            name="ck_salary_inflows_pay_cycle_format",
        ),
        sa.CheckConstraint(
            "status IN ('confirmed')",
            name="ck_salary_inflows_status_valid",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["salary_account_id"], ["salary_accounts.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["journal_entry_id"],
            ["ledger_journal_entries.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("journal_entry_id"),
        sa.UniqueConstraint(
            "provider",
            "provider_reference",
            name="uq_salary_inflows_provider_reference",
        ),
    )
    op.create_index("ix_salary_inflows_user_id", "salary_inflows", ["user_id"], unique=False)
    op.create_index(
        "ix_salary_inflows_salary_account_id",
        "salary_inflows",
        ["salary_account_id"],
        unique=False,
    )

    op.create_table(
        "webhook_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_event_id", sa.String(length=160), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column(
            "signature_valid",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "processed_status",
            sa.String(length=20),
            server_default=sa.text("'received'"),
            nullable=False,
        ),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_webhook_events_provider_nonempty",
        ),
        sa.CheckConstraint(
            "length(trim(provider_event_id)) > 0",
            name="ck_webhook_events_event_id_nonempty",
        ),
        sa.CheckConstraint(
            "length(trim(event_type)) > 0",
            name="ck_webhook_events_event_type_nonempty",
        ),
        sa.CheckConstraint(
            "processed_status IN ('received', 'processed', 'ignored', 'failed')",
            name="ck_webhook_events_processed_status_valid",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "provider_event_id",
            name="uq_webhook_events_provider_event_id",
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("webhook_events")
    op.drop_index("ix_salary_inflows_salary_account_id", table_name="salary_inflows")
    op.drop_index("ix_salary_inflows_user_id", table_name="salary_inflows")
    op.drop_table("salary_inflows")
    op.drop_table("salary_accounts")
