"""Copie locale de l'APK Android publié sur GitHub Releases (ADR-047).

La CI de l'appli publie, pour chaque tag `v*`, deux fichiers dans la release :
`escarcelle-vX.Y.Z.apk` et `escarcelle-vX.Y.Z.json` (version, sha256, taille). Le serveur
copie le plus récent dans `data/apk/` et le sert aux téléphones sur le réseau local
(`api/routes/app_update.py`) : seuls le serveur et la CI parlent à GitHub.

Fichiers tenus dans `apk_dir` :
- `escarcelle-<versionCode>.apk` : la version servie, plus la précédente (pour référence) ;
- `latest.json` : métadonnées de la version servie, écrit en dernier, de façon atomique ;
- `status.json` : date et résultat de la dernière vérification (affichés sur le dashboard).
"""

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from escarcelle.config import Settings

log = logging.getLogger(__name__)

APPLICATION_ID = "io.github.tgoeury.escarcelle"
LATEST = "latest.json"
STATUS = "status.json"
KEEP = 2  # version servie + la précédente
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


@dataclass(frozen=True)
class ApkInfo:
    version_code: int
    version_name: str
    sha256: str
    size: int
    file: str
    notes: str = ""
    published_at: str | None = None
    fetched_at: str | None = None
    source_url: str | None = None

    def path(self, settings: Settings) -> Path:
        return settings.apk_dir / self.file


@dataclass(frozen=True)
class MirrorResult:
    """Issue d'une vérification : `updated` si une nouvelle version vient d'être copiée."""

    ok: bool
    updated: bool = False
    version_name: str | None = None
    error: str | None = None


class MirrorError(Exception):
    """Release absente ou incohérente : message affiché tel quel sur le dashboard."""


def _write_json(path: Path, data: dict[str, Any]) -> None:
    partial = path.with_suffix(".part")
    partial.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(partial, path)


def current(settings: Settings) -> ApkInfo | None:
    """Version servie aux téléphones, ou None si aucune (ou si le fichier a disparu)."""
    try:
        data = json.loads((settings.apk_dir / LATEST).read_text(encoding="utf-8"))
        info = ApkInfo(**data)
    except (OSError, ValueError, TypeError):
        return None
    return info if info.path(settings).is_file() else None


def last_status(settings: Settings) -> dict[str, Any]:
    try:
        data: dict[str, Any] = json.loads((settings.apk_dir / STATUS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data


def _headers(settings: Settings) -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "escarcelle-server"}
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    return headers


def _asset(release: dict[str, Any], suffix: str) -> dict[str, Any]:
    for asset in release.get("assets") or []:
        name = str(asset.get("name", ""))
        if name.startswith("escarcelle-") and name.endswith(suffix):
            return dict(asset)
    tag = release.get("tag_name")
    raise MirrorError(f"la release {tag} n'a pas de fichier escarcelle-*{suffix}")


def _metadata(client: httpx.Client, release: dict[str, Any]) -> dict[str, Any]:
    response = client.get(_asset(release, ".json")["browser_download_url"])
    response.raise_for_status()
    meta: dict[str, Any] = response.json()
    if meta.get("application_id") != APPLICATION_ID:
        raise MirrorError(f"APK d'une autre application : {meta.get('application_id')}")
    try:
        clean: dict[str, Any] = {
            "version_code": int(meta["version_code"]),
            "version_name": str(meta["version_name"]),
            "size": int(meta["size"]),
            "sha256": str(meta["sha256"]).lower(),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise MirrorError("métadonnées de la release incomplètes") from exc
    if len(clean["sha256"]) != 64:
        raise MirrorError("métadonnées de la release incomplètes (sha256)")
    return clean


def _download(client: httpx.Client, url: str, target: Path, sha256: str, size: int) -> None:
    """Télécharge vers un .part, vérifie taille et sha256, puis renomme (jamais d'APK partiel)."""
    partial = target.with_suffix(".part")
    digest = hashlib.sha256()
    written = 0
    try:
        with client.stream("GET", url) as response, partial.open("wb") as out:
            response.raise_for_status()
            for chunk in response.iter_bytes(64 * 1024):
                out.write(chunk)
                digest.update(chunk)
                written += len(chunk)
        if written != size or digest.hexdigest() != sha256.lower():
            raise MirrorError("APK téléchargé corrompu (taille ou sha256 différents de la release)")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _prune(settings: Settings) -> None:
    def code(path: Path) -> int:
        try:
            return int(path.stem.removeprefix("escarcelle-"))
        except ValueError:
            return -1

    apks = sorted(settings.apk_dir.glob("escarcelle-*.apk"), key=code, reverse=True)
    for old in apks[KEEP:]:
        old.unlink(missing_ok=True)


def refresh(settings: Settings, client: httpx.Client | None = None) -> MirrorResult:
    """Copie la dernière release si elle est plus récente que la version servie."""
    settings.apk_dir.mkdir(parents=True, exist_ok=True)
    own = client is None
    http = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        response = http.get(
            f"https://api.github.com/repos/{settings.apk_github_repo}/releases/latest",
            headers=_headers(settings),
        )
        if response.status_code == 404:
            raise MirrorError("aucune release publiée sur GitHub")
        response.raise_for_status()
        release: dict[str, Any] = response.json()
        meta = _metadata(http, release)
        served = current(settings)
        if served is not None and served.version_code >= meta["version_code"]:
            result = MirrorResult(ok=True, version_name=served.version_name)
        else:
            info = ApkInfo(
                version_code=meta["version_code"],
                version_name=meta["version_name"],
                sha256=meta["sha256"],
                size=meta["size"],
                file=f"escarcelle-{meta['version_code']}.apk",
                notes=str(release.get("body") or "").strip(),
                published_at=release.get("published_at"),
                fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
                source_url=release.get("html_url"),
            )
            apk = _asset(release, ".apk")
            _download(
                http, apk["browser_download_url"], info.path(settings), info.sha256, info.size
            )
            _write_json(settings.apk_dir / LATEST, asdict(info))
            _prune(settings)
            log.info("APK Android %s copié depuis GitHub", info.version_name)
            result = MirrorResult(ok=True, updated=True, version_name=info.version_name)
    except MirrorError as exc:
        result = MirrorResult(ok=False, error=str(exc))
    except (httpx.HTTPError, ValueError) as exc:
        result = MirrorResult(ok=False, error=f"GitHub injoignable ou réponse invalide : {exc}")
    finally:
        if own:
            http.close()
    if result.error:
        log.warning("copie de l'APK Android : %s", result.error)
    _write_json(
        settings.apk_dir / STATUS,
        {"checked_at": datetime.now(UTC).isoformat(timespec="seconds"), "error": result.error},
    )
    return result


async def mirror_loop(settings: Settings) -> None:
    """Boucle de fond : une vérification au démarrage, puis toutes les `apk_check_hours`."""
    while True:
        try:
            await asyncio.to_thread(refresh, settings)
        except Exception:
            log.exception("copie de l'APK Android en échec")
        await asyncio.sleep(settings.apk_check_hours * 3600)
