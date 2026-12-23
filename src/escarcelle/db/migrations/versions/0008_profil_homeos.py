"""Lien entre une personne et son profil homeOS (ADR-055).

Révision : 0008
Précédente : 0007
Créée le : 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("person", schema=None) as batch_op:
        batch_op.add_column(sa.Column("homeos_profile_id", sa.String(length=32), nullable=True))
    # Unique parmi les personnes vivantes seulement (index partiel SQLite).
    op.create_index(
        "uq_person_homeos_profile",
        "person",
        ["homeos_profile_id"],
        unique=True,
        sqlite_where=sa.text("homeos_profile_id IS NOT NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_person_homeos_profile", table_name="person")
    with op.batch_alter_table("person", schema=None) as batch_op:
        batch_op.drop_column("homeos_profile_id")
