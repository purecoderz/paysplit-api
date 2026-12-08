"""add attempts column to auth_tokens

Revision ID: e8fadec6ef5d
Revises: 4ba69b978e88
Create Date: 2026-12-08 20:41:56.740090

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e8fadec6ef5d'
down_revision: Union[str, Sequence[str], None] = '4ba69b978e88'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "auth_tokens",
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_check_constraint(
        "ck_auth_tokens_attempts_nonneg", "auth_tokens", "attempts >= 0"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "ck_auth_tokens_attempts_nonneg", "auth_tokens", type_="check"
    )
    op.drop_column("auth_tokens", "attempts")
