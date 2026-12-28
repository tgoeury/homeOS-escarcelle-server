"""Profils homeOS (portail) vus par Escarcelle (ADR-055).

Profil courant du navigateur (`?hos_profile=`, puis cookie posé par le sélecteur du
portail), thème par défaut tiré de ses préférences globales, liste des profils pour les
lier aux personnes. Passe par le SDK `homeos_profiles` (copié tel quel), qui ne lève
jamais : portail injoignable = pas de profil, le dashboard s'affiche quand même.
"""

import time
from typing import Any

from fastapi import Request

from escarcelle import homeos_profiles

SERVICE_ID = "escarcelle"  # id de la fiche du catalogue, scope de nos préférences
# Thème global homeOS → valeur de `data-theme` du dashboard (ADR-046).
COZY_THEMES = {
    "flambee": "Flambée",
    "maroquin": "Maroquin",
    "quinquet": "Quinquet",
    "alcove": "Alcôve",
    "soupente": "Soupente",
}  # thèmes douillets de la charte : même nom des deux côtés (static/theme-douillets.css)
THEMES = {"homeos": "homeos", "clair": "light", "sombre": "dark"} | {t: t for t in COZY_THEMES}
# Un profil lu (ou un échec) est gardé une minute : une page n'attend pas le portail à
# chaque affichage, et un portail injoignable ne ralentit qu'une page par minute.
TTL = 60.0

_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_list_cache: list[tuple[float, list[dict[str, Any]]]] = []


def clear_cache() -> None:
    _cache.clear()
    _list_cache.clear()


def enabled() -> bool:
    """Le portail homeOS est-il configuré (HOMEOS_PORTAL_URL) ?"""
    return homeos_profiles.portal_url() is not None


def portal_url() -> str | None:
    return homeos_profiles.portal_url()


def current_id(request: Request) -> str | None:
    return homeos_profiles.current_profile_id(request.query_params, request.cookies)


def profile(pid: str) -> dict[str, Any] | None:
    now = time.monotonic()
    hit = _cache.get(pid)
    if hit is not None and now - hit[0] < TTL:
        return hit[1]
    found = homeos_profiles.get_profile(pid)
    _cache[pid] = (now, found)
    return found


def default_theme(request: Request) -> str | None:
    """Thème du profil courant, à appliquer si ce navigateur n'en a pas choisi ; None si
    pas de profil, pas de portail ou pas de thème dans ses préférences globales."""
    pid = current_id(request)
    if pid is None or not enabled():
        return None
    found = profile(pid) or {}
    theme = (found.get("prefs") or {}).get("global", {}).get("theme")
    return THEMES.get(theme) if isinstance(theme, str) else None


def list_all() -> list[dict[str, Any]]:
    """Profils du portail ([] si non configuré ou injoignable)."""
    if not enabled():
        return []
    now = time.monotonic()
    if _list_cache and now - _list_cache[0][0] < TTL:
        return _list_cache[0][1]
    found = homeos_profiles.list_profiles()
    _list_cache[:] = [(now, found)]
    return found


def create(pseudo: str) -> dict[str, Any] | None:
    """Crée le profil homeOS ; None si le pseudo est pris ou le portail injoignable."""
    if not enabled():
        return None
    created = homeos_profiles.create_profile(pseudo, created_by=SERVICE_ID)
    clear_cache()
    return created


def picker_tag() -> str:
    """Balise du sélecteur de profil du portail ('' sans portail)."""
    return homeos_profiles.picker_tag(SERVICE_ID)
