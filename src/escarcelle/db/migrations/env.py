"""Environnement Alembic : le moteur est fourni par l'application (session.alembic_config)."""

from alembic import context
from sqlalchemy import Engine, create_engine

import escarcelle.db.models  # noqa: F401  (enregistre les tables dans les métadonnées)
from escarcelle.db.base import Base

config = context.config
engine = config.attributes.get("engine")
if not isinstance(engine, Engine):
    # Lancement direct en ligne de commande : base indiquée par -x db=chemin.
    engine = create_engine(f"sqlite:///{context.get_x_argument(as_dictionary=True)['db']}")

with engine.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=True,  # SQLite ne sait pas modifier une colonne sans recréer la table
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()
    connection.commit()
