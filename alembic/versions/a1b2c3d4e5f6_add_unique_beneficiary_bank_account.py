"""add unique index on beneficiaries(user_id, bank_code, account_number)

Revision ID: a1b2c3d4e5f6
Revises: 9c4e1a7d2b05
Create Date: 2026-12-12 14:37:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, Sequence[str], None] = "9c4e1a7d2b05"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Soft-delete any pre-existing duplicate active beneficiaries per
    # (user_id, bank_code, account_number), keeping the oldest record (or one
    # referenced by a non-deleted split rule) so the unique index builds cleanly.
    op.execute(
        """
        WITH ranked AS (
            SELECT
                b.id,
                ROW_NUMBER() OVER (
                    PARTITION BY b.user_id, b.bank_code, b.account_number
                    ORDER BY
                        EXISTS (
                            SELECT 1 FROM split_rules sr
                            WHERE sr.beneficiary_id = b.id AND sr.deleted_at IS NULL
                        ) DESC,
                        b.created_at ASC,
                        b.id ASC
                ) AS rn
            FROM beneficiaries b
            WHERE b.deleted_at IS NULL
        )
        UPDATE beneficiaries
        SET deleted_at = NOW()
        WHERE id IN (SELECT id FROM ranked WHERE rn > 1);
        """
    )

    op.create_index(
        "uq_beneficiaries_user_bank_account",
        "beneficiaries",
        ["user_id", "bank_code", "account_number"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_beneficiaries_user_bank_account",
        table_name="beneficiaries",
    )
