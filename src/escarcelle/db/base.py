"""Base déclarative, colonnes communes aux objets synchronisés et attribution des révisions."""

import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Integer, MetaData, String, TypeDecorator, event, text
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class UTCDateTime(TypeDecorator[datetime]):
    """Horodatage toujours en UTC : stocké sans fuseau (SQLite n'en garde pas), relu avec."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("horodatage sans fuseau horaire")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


def utcnow() -> datetime:
    """Maintenant, en UTC, à la milliseconde (précision échangée avec les téléphones)."""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def uuid7() -> str:
    """UUIDv7 (RFC 9562) : triable dans le temps, généré sans coordination (ADR-008)."""
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= ((rand >> 62) & 0xFFF) << 64
    value |= 0b10 << 62
    value |= rand & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class Synced:
    """Colonnes de tout objet synchronisé avec les téléphones (architecture.md § 3)."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_by: Mapped[str | None] = mapped_column(String(36))
    device_id: Mapped[str | None] = mapped_column(String(36))
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revision: Mapped[int] = mapped_column(Integer, default=0, index=True)


class SyncState(Base):
    """Compteur global de révisions : une seule ligne, id = 1."""

    __tablename__ = "sync_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)


def current_revision(session: Session) -> int:
    value = session.execute(text("SELECT revision FROM sync_state WHERE id = 1")).scalar()
    return int(value or 0)


@event.listens_for(Session, "before_flush")
def _assign_revision(session: Session, flush_context: Any, instances: Any) -> None:
    """Toute écriture d'un objet synchronisé reçoit la révision suivante du compteur global.

    Une révision par flush suffit : la synchro tire « tout ce qui est > curseur », et SQLite
    n'a qu'un écrivain à la fois, donc les révisions ne se croisent pas.
    """
    touched = [
        obj
        for obj in (*session.new, *session.dirty)
        if isinstance(obj, Synced) and (obj in session.new or session.is_modified(obj))
    ]
    if not touched:
        return
    revision = session.execute(
        text("UPDATE sync_state SET revision = revision + 1 WHERE id = 1 RETURNING revision")
    ).scalar_one()
    for obj in touched:
        obj.revision = int(revision)
