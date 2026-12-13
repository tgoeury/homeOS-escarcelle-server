"""Factures et abonnements proposés à la fusion d'une ligne de relevé.

Révision : 0006
Précédente : 0005
Créée le : 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("statement_line", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("bill_candidates", sa.JSON(), nullable=False, server_default="[]")
        )


def downgrade() -> None:
    with op.batch_alter_table("statement_line", schema=None) as batch_op:
        batch_op.drop_column("bill_candidates")
