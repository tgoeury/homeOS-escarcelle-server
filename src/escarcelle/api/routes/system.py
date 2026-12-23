"""Santé du serveur, appairage des téléphones, synchronisation."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle import API_VERSION, __version__, profiles
from escarcelle.api.deps import (
    Caller,
    get_caller,
    get_database,
    get_session,
    get_settings,
    public_url,
)
from escarcelle.api.schemas import Id
from escarcelle.config import Settings
from escarcelle.db.base import current_revision, utcnow
from escarcelle.db.models import Device, Person
from escarcelle.db.session import Database
from escarcelle.entities import BY_NAME, envelope, iso, live
from escarcelle.services import calc, pairing
from escarcelle.sync.engine import SyncRequest, SyncResponse, sync

router = APIRouter()


@router.get("/health", tags=["système"])
def health(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Sans authentification : l'app s'en sert pour savoir si le serveur est joignable,
    vérifier la compatibilité de l'API et découvrir une nouvelle adresse (ADR-027)."""
    return {
        "status": "ok",
        "app": "escarcelle",
        "version": __version__,
        "api_version": API_VERSION,
        "revision": current_revision(session),
        "server_time": iso(utcnow()),
        "public_url": public_url(request, session, settings),
        # Portail homeOS (HOMEOS_PORTAL_URL) : l'app y lit les profils (ADR-055). Nul hors homeOS.
        "homeos_portal_url": profiles.portal_url(),
    }


class ClaimRequest(BaseModel):
    code: Annotated[str, StringConstraints(pattern=r"^\s*\d{6}\s*$")]
    device_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""
    platform: Annotated[str, StringConstraints(max_length=40)] | None = None


@router.post("/pairing/claim", tags=["appairage"])
def claim(
    body: ClaimRequest,
    request: Request,
    database: Database = Depends(get_database),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Échange le code affiché par le dashboard contre un jeton (renvoyé une seule fois)."""
    with database.session() as session:
        try:
            device, token = pairing.claim(session, body.code, body.device_name, body.platform)
        except pairing.PairingError:
            device = None  # l'erreur est comptée : on valide la session avant de répondre
        else:
            session.flush()
            persons = [envelope(BY_NAME["person"], p) for p in live(session, Person)]
            household = envelope(BY_NAME["household"], calc.household(session))
            url = public_url(request, session, settings)
    if device is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "code invalide, expiré ou déjà utilisé")
    return {
        "token": token,
        "device_id": device.id,
        "api_version": API_VERSION,
        "public_url": url,
        "homeos_portal_url": profiles.portal_url(),
        "household": household,
        "persons": persons,
    }


class DeviceUpdate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    person_id: Id | None = None


@router.get("/devices/me", tags=["appairage"])
def my_device(caller: Caller = Depends(get_caller)) -> dict[str, Any]:
    if caller.device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "requête sans appareil")
    return _device_json(caller.device)


@router.put("/devices/me", tags=["appairage"])
def update_my_device(
    body: DeviceUpdate,
    caller: Caller = Depends(get_caller),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Le téléphone indique qui l'utilise (choix mémorisé dans l'app, A-13)."""
    device = session.get(Device, caller.device_id) if caller.device else None
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "requête sans appareil")
    if body.person_id is not None and session.get(Person, body.person_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "personne inconnue")
    if body.name:
        device.name = body.name
    device.person_id = body.person_id
    return _device_json(device)


def _device_json(device: Device) -> dict[str, Any]:
    return {
        "id": device.id,
        "name": device.name,
        "platform": device.platform,
        "person_id": device.person_id,
        "created_at": iso(device.created_at),
        "last_seen_at": iso(device.last_seen_at),
    }


@router.post("/sync", tags=["synchronisation"])
def synchronize(
    body: SyncRequest,
    caller: Caller = Depends(get_caller),
    session: Session = Depends(get_session),
) -> SyncResponse:
    """Pousse les modifications du téléphone et renvoie celles des autres (ADR-008)."""
    person_id = body.person_id or caller.person_id
    response = sync(
        session, body.model_copy(update={"person_id": person_id}), caller.device_id, utcnow()
    )
    # Mémorise qui utilise ce téléphone, une fois la personne connue du serveur (elle peut
    # avoir été créée par ce lot même, lors de l'accueil dans l'app).
    device = session.get(Device, caller.device_id)
    if device is not None and person_id and session.get(Person, person_id) is not None:
        device.person_id = person_id
    return response


def devices(session: Session) -> list[Device]:
    return list(session.scalars(select(Device).order_by(Device.created_at)))
