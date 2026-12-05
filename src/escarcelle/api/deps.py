"""Dépendances communes des routes : session de base, appareil authentifié, réglages."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from escarcelle.config import Settings
from escarcelle.db.base import utcnow
from escarcelle.db.models import Device
from escarcelle.db.session import Database
from escarcelle.services import calc, pairing

# Écriture faite depuis le serveur lui-même (dashboard, tâche planifiée).
SERVER_DEVICE_ID = "server"


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_database(request: Request) -> Database:
    database: Database = request.app.state.database
    return database


def get_session(database: Database = Depends(get_database)) -> Iterator[Session]:
    with database.session() as session:
        yield session


# Version de l'appli envoyée par le téléphone : « android/<versionCode>/<versionName> ».
APP_HEADER = "x-escarcelle-app"


def _record_app_version(device: Device, header: str | None) -> None:
    """Mémorise la version de l'appli du téléphone ; n'écrit en base que si elle change."""
    if not header:
        return
    parts = header.strip().split("/", 2)
    if len(parts) != 3 or not parts[1].isdigit():
        return
    code, name = int(parts[1]), parts[2][:40]
    if device.app_version_code != code or device.app_version_name != name:
        device.app_version_code = code
        device.app_version_name = name


@dataclass(frozen=True)
class Caller:
    """Auteur d'une requête : un téléphone appairé, ou le serveur en mode développement."""

    device_id: str
    person_id: str | None
    device: Device | None


def get_caller(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Caller:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token:
        device = pairing.authenticate(session, token.strip())
        if device is not None:
            now = utcnow()
            if device.last_seen_at is None or now - device.last_seen_at > timedelta(minutes=1):
                device.last_seen_at = now
            _record_app_version(device, request.headers.get(APP_HEADER))
            return Caller(device.id, device.person_id, device)
    if not settings.require_token:
        return Caller(SERVER_DEVICE_ID, None, None)
    raise HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "jeton d'appareil absent, invalide ou révoqué : appairez le téléphone",
        headers={"WWW-Authenticate": "Bearer"},
    )


def public_url(request: Request, session: Session, settings: Settings) -> str:
    """Adresse annoncée aux téléphones : réglage du foyer, puis variable d'environnement,
    puis l'adresse par laquelle le navigateur a joint le serveur."""
    configured = calc.household(session).public_url or settings.public_url
    return (configured or str(request.base_url)).rstrip("/")
