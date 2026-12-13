"""Solde des comptes par recalage : date et montant du dernier recalage.

Révision : 0007
Précédente : 0006
Créée le : 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("account", schema=None) as batch_op:
        batch_op.add_column(sa.Column("balance_date", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("balance_amount", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("account", schema=None) as batch_op:
        batch_op.drop_column("balance_amount")
        batch_op.drop_column("balance_date")
