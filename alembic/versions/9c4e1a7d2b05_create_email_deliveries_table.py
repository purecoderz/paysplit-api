"""create email_deliveries table

Revision ID: 9c4e1a7d2b05
Revises: f2b452577c39
Create Date: 2026-12-10 03:20:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "9c4e1a7d2b05"
down_revision: Union[str, Sequence[str], None] = "f2b452577c39"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "email_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("dedupe_key", sa.String(length=160), nullable=False),
        sa.Column("recipient_email", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.String(length=255), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('kyc_result', 'salary_received', 'disbursement_receipt', "
            "'transfer_failed', 'monthly_summary')",
            name="ck_email_deliveries_event_type_valid",
        ),
        sa.CheckConstraint(
            "status IN ('sent', 'failed')",
            name="ck_email_deliveries_status_valid",
        ),
        sa.CheckConstraint(
            "length(trim(dedupe_key)) > 0",
            name="ck_email_deliveries_dedupe_key_nonempty",
        ),
        sa.CheckConstraint(
            "length(trim(recipient_email)) > 0",
            name="ck_email_deliveries_recipient_nonempty",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key"),
    )
    op.create_index(
        "ix_email_deliveries_user_created",
        "email_deliveries",
        ["user_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_email_deliveries_event_type",
        "email_deliveries",
        ["event_type"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_email_deliveries_event_type", table_name="email_deliveries")
    op.drop_index("ix_email_deliveries_user_created", table_name="email_deliveries")
    op.drop_table("email_deliveries")
