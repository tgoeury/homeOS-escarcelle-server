"""Version de l'appli Android de chaque téléphone (ADR-047).

Révision : 0005
Précédente : 0004
Créée le : 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("device", schema=None) as batch_op:
        batch_op.add_column(sa.Column("app_version_code", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("app_version_name", sa.String(length=40), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("device", schema=None) as batch_op:
        batch_op.drop_column("app_version_name")
        batch_op.drop_column("app_version_code")
