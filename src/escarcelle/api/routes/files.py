"""Fichiers des pièces jointes (ADR-021).

Les métadonnées (`attachment`) se synchronisent comme les autres objets ; le fichier suit
séparément : PUT après la synchro des métadonnées, GET à la demande.
"""

import hashlib
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from escarcelle.api.deps import Caller, get_caller, get_session, get_settings
from escarcelle.api.schemas import ALLOWED_MIME, Id
from escarcelle.config import Settings
from escarcelle.db.base import utcnow
from escarcelle.db.models import Attachment
from escarcelle.entities import BY_NAME, envelope

router = APIRouter(prefix="/attachments", tags=["attachments"])

# Signatures de début de fichier : le type annoncé doit correspondre au contenu.
MAGIC = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),
    "application/pdf": (b"%PDF",),
}


def _attachment(session: Session, attachment_id: str) -> Attachment:
    obj = session.get(Attachment, attachment_id)
    if obj is None or obj.deleted_at is not None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "pièce jointe inconnue : synchronisez ses métadonnées avant d'envoyer le fichier",
        )
    return obj


@router.put("/{attachment_id}/file")
async def upload(
    attachment_id: Id,
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    obj = _attachment(session, attachment_id)
    content = await request.body()
    if not content:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "fichier vide")
    if len(content) > settings.attachment_max_bytes:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "fichier trop volumineux")
    if obj.mime not in ALLOWED_MIME or not content.startswith(MAGIC[obj.mime]):
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"le contenu n'est pas du {obj.mime}"
        )
    settings.attachments_dir.mkdir(parents=True, exist_ok=True)
    final = settings.attachments_dir / attachment_id
    partial = final.with_suffix(".part")
    partial.write_bytes(content)
    os.replace(partial, final)  # écriture atomique : jamais de fichier à moitié écrit
    obj.size = len(content)
    obj.sha256 = hashlib.sha256(content).hexdigest()
    obj.has_file = True
    obj.updated_at = utcnow()
    obj.device_id = caller.device_id
    session.flush()
    return envelope(BY_NAME["attachment"], obj)


@router.get("/{attachment_id}/file")
def download(
    attachment_id: Id,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    _caller: Caller = Depends(get_caller),
) -> FileResponse:
    obj = _attachment(session, attachment_id)
    path = settings.attachments_dir / attachment_id
    if not obj.has_file or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "fichier pas encore envoyé")
    return FileResponse(path, media_type=obj.mime, filename=obj.original_name or attachment_id)
