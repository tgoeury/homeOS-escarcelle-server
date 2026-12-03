"""Appairage des téléphones (ADR-009) : code à 6 chiffres → jeton propre au téléphone.

- un code vaut 10 minutes, une seule fois ;
- chaque code faux compte comme une erreur pour tous les codes en cours ; à 5 erreurs, ils
  sont invalidés : il faut en générer un nouveau depuis le dashboard ;
- seuls des empreintes SHA-256 sont stockées (code et jeton).
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.db.base import utcnow, uuid7
from escarcelle.db.models import Device, PairingCode

CODE_TTL = timedelta(minutes=10)
MAX_FAILURES = 5


class PairingError(Exception):
    """Code invalide, expiré ou bloqué."""


@dataclass(frozen=True)
class NewCode:
    code: str
    expires_at: datetime


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _active(session: Session, now: datetime) -> list[PairingCode]:
    return list(
        session.scalars(
            select(PairingCode).where(
                PairingCode.used_at.is_(None),
                PairingCode.expires_at > now,
                PairingCode.failures < MAX_FAILURES,
            )
        )
    )


def create_code(session: Session) -> NewCode:
    """Nouveau code ; les codes précédents encore valides sont annulés."""
    now = utcnow()
    for old in _active(session, now):
        old.used_at = now
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires = now + CODE_TTL
    session.add(PairingCode(id=uuid7(), code_hash=digest(code), expires_at=expires))
    return NewCode(code, expires)


def claim(session: Session, code: str, name: str, platform: str | None) -> tuple[Device, str]:
    """Échange un code contre un nouvel appareil et son jeton (renvoyé une seule fois)."""
    now = utcnow()
    candidates = _active(session, now)
    wanted = digest(code.strip())
    match = next((c for c in candidates if hmac.compare_digest(c.code_hash, wanted)), None)
    if match is None:
        for c in candidates:
            c.failures += 1
        raise PairingError("code invalide ou expiré")
    match.used_at = now
    token = secrets.token_urlsafe(32)
    device = Device(
        id=uuid7(), name=name.strip()[:80] or "?", platform=platform, token_hash=digest(token)
    )
    session.add(device)
    return device, token


def authenticate(session: Session, token: str) -> Device | None:
    device = session.scalar(select(Device).where(Device.token_hash == digest(token)))
    if device is None or device.revoked_at is not None:
        return None
    return device


def revoke(session: Session, device_id: str) -> bool:
    device = session.get(Device, device_id)
    if device is None or device.revoked_at is not None:
        return False
    device.revoked_at = utcnow()
    return True
