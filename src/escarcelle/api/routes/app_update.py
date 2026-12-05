"""Mise à jour de l'appli Android depuis le serveur (ADR-047).

Ces deux routes ne changent jamais de forme ni d'adresse, même quand `API_VERSION` évolue :
c'est par elles qu'un téléphone resté sur une ancienne version rattrape son retard.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse

from escarcelle.api.deps import Caller, get_caller, get_settings
from escarcelle.config import Settings
from escarcelle.jobs.apk_mirror import ApkInfo, current

router = APIRouter(prefix="/app/android", tags=["application"])

APK_MIME = "application/vnd.android.package-archive"


def _served(settings: Settings) -> ApkInfo:
    info = current(settings)
    if info is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "aucune version de l'appli sur le serveur")
    return info


@router.get("")
def latest(
    settings: Settings = Depends(get_settings), _caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    info = _served(settings)
    return {
        "version_code": info.version_code,
        "version_name": info.version_name,
        "sha256": info.sha256,
        "size": info.size,
        "notes": info.notes,
        "published_at": info.published_at,
    }


@router.get("/apk")
def apk(
    settings: Settings = Depends(get_settings), _caller: Caller = Depends(get_caller)
) -> FileResponse:
    info = _served(settings)
    return FileResponse(
        info.path(settings), media_type=APK_MIME, filename=f"escarcelle-{info.version_name}.apk"
    )
