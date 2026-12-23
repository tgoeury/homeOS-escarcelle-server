# homeos_profiles v1
# ──────────────────────────────────────────────────────────────────────────────
# Profils homeOS (à la Netflix, sans mot de passe), lus et créés via l'API du
# portail principal.
#
# Référence : portal/sdk/homeos_profiles.py. Ce fichier est COPIÉ tel quel dans
# chaque service (comme homeos_announce.py) : ne pas le modifier sur place.
# Corriger la référence, incrémenter la version de la 1re ligne, puis recopier
# partout.
#
# Dépendances : stdlib uniquement (urllib.request, json).
#
#   from homeos_profiles import current_profile_id, get_profile, picker_tag
#
#   pid = current_profile_id(request.query_params, request.cookies)
#   profile = get_profile(pid) if pid else None
#   theme = (profile or {}).get("prefs", {}).get("global", {}).get("theme", "homeos")
#   html_head += picker_tag("escarcelle")     # sélecteur de profil dans la page
#
# Ne lève jamais sur un échec réseau ou HTTP : renvoie [] / None / {} / False et
# journalise un avertissement (logger "homeos_profiles"). Un portail absent
# n'empêche pas le service de fonctionner.
#
# Variable d'environnement (posée par le deployer dans chaque compose) :
#   HOMEOS_PORTAL_URL   adresse du portail principal, ex. http://192.168.1.19
# Détail de l'API : portal/README.md, section « Profils ».
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import html
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

SDK_VERSION = "1"
TIMEOUT = 3.0
PICKER_SCRIPT_PATH = "/static/sdk/profile-picker.js"
PARAM = "hos_profile"  # paramètre d'URL et cookie du profil courant

log = logging.getLogger("homeos_profiles")

_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MISSING = object()


def portal_url() -> str | None:
    """Adresse du portail (HOMEOS_PORTAL_URL), sans / final ; None si absente."""
    value = os.environ.get("HOMEOS_PORTAL_URL", "").strip().rstrip("/")
    return value or None


def _q(part: str) -> str:
    return urllib.parse.quote(str(part), safe="")


def _request(method: str, path: str, body: Any = _MISSING) -> tuple[int, Any]:
    """(statut HTTP, JSON décodé) ; statut 0 si le portail est injoignable."""
    base = portal_url()
    if base is None:
        log.warning("HOMEOS_PORTAL_URL absent : profils homeOS indisponibles")
        return 0, None
    data = None
    headers = {"Accept": "application/json"}
    if body is not _MISSING:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read() or b"{}").get("detail", "")
        except Exception:  # noqa: BLE001
            detail = ""
        return exc.code, {"detail": detail}
    except Exception as exc:  # noqa: BLE001 — ne jamais casser le service appelant
        log.warning("Portail homeOS injoignable (%s %s) : %s", method, path, exc)
        return 0, None


def _fail(status: int, what: str, body: Any) -> None:
    if status:  # 0 : déjà journalisé
        detail = body.get("detail") if isinstance(body, dict) else ""
        log.warning("Profils homeOS : %s → HTTP %s %s", what, status, detail or "")


def list_profiles() -> list[dict]:
    status, body = _request("GET", "/api/profiles")
    if status == 200 and isinstance(body, dict) and isinstance(body.get("profiles"), list):
        return body["profiles"]
    _fail(status, "liste", body)
    return []


def get_profile(pid: str) -> dict | None:
    if not isinstance(pid, str) or not _PROFILE_ID_RE.match(pid):
        return None
    status, body = _request("GET", f"/api/profiles/{_q(pid)}")
    if status == 200 and isinstance(body, dict):
        return body
    if status != 404:  # profil supprimé : cas normal, pas d'avertissement
        _fail(status, f"profil {pid}", body)
    return None


def create_profile(pseudo: str, *, color: str | None = None, email: str | None = None,
                   synology_chat: str | None = None, created_by: str) -> dict | None:
    """Crée un profil ; None si le pseudo est pris (409), invalide ou si le portail
    est injoignable. `created_by` : id du service appelant."""
    payload = {"pseudo": pseudo, "created_by": created_by}
    for key, value in (("color", color), ("email", email), ("synology_chat", synology_chat)):
        if value is not None:
            payload[key] = value
    status, body = _request("POST", "/api/profiles", payload)
    if status == 201 and isinstance(body, dict):
        return body
    _fail(status, f"création de « {pseudo} »", body)
    return None


def get_prefs(pid: str, scope: str) -> dict:
    """Préférences du profil pour un scope ("global" ou id de service) ; {} sinon."""
    status, body = _request("GET", f"/api/profiles/{_q(pid)}/prefs/{_q(scope)}")
    if status == 200 and isinstance(body, dict):
        return body
    _fail(status, f"préférences {pid}/{scope}", body)
    return {}


def set_prefs(pid: str, scope: str, values: dict) -> bool:
    """Remplace l'objet entier des préférences du scope. True si enregistré."""
    status, body = _request("PUT", f"/api/profiles/{_q(pid)}/prefs/{_q(scope)}", values)
    if status == 200:
        return True
    _fail(status, f"écriture des préférences {pid}/{scope}", body)
    return False


def find_by_synology(name: str) -> dict | None:
    """Profil dont le pseudo Synology Chat vaut `name` (sans tenir compte de la casse)."""
    if not isinstance(name, str) or not name.strip():
        return None
    key = name.strip().casefold()
    for profile in list_profiles():
        if (profile.get("synology_chat") or "").casefold() == key:
            return profile
    return None


def current_profile_id(query: Mapping[str, str], cookies: Mapping[str, str]) -> str | None:
    """Profil courant d'une requête : paramètre ?hos_profile=, sinon cookie hos_profile.
    None si absent ou si l'id n'a pas le format d'un id de profil."""
    value = query.get(PARAM) or cookies.get(PARAM)
    if isinstance(value, str) and _PROFILE_ID_RE.match(value):
        return value
    return None


def picker_tag(service_id: str) -> str:
    """Balise <script> du sélecteur de profil servi par le portail, à mettre dans
    les pages du service. Chaîne vide si HOMEOS_PORTAL_URL est absent.
    ValueError si `service_id` n'est pas un id de service valide."""
    if not _SERVICE_ID_RE.match(service_id or ""):
        raise ValueError(f"id de service invalide : {service_id!r}")
    base = portal_url()
    if base is None:
        return ""
    src = html.escape(base + PICKER_SCRIPT_PATH, quote=True)
    return f'<script src="{src}" data-service="{service_id}" defer></script>'
