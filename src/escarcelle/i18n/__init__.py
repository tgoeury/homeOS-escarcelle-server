"""Traductions (ADR-031) : un catalogue JSON par langue, clés identiques partout.

Ajouter une langue = ajouter un fichier `<code>.json` ; une clé absente retombe sur
l'anglais, puis sur la clé elle-même (jamais d'erreur à l'affichage).
"""

import json
from functools import cache
from pathlib import Path

DIR = Path(__file__).parent
FALLBACK = "en"


@cache
def catalog(locale: str) -> dict[str, str]:
    path = DIR / f"{locale}.json"
    if not path.is_file():
        return {}
    data: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    return data


def available_locales() -> list[str]:
    return sorted(p.stem for p in DIR.glob("*.json"))


def normalize(locale: str | None) -> str:
    """« fr-FR » → « fr » si disponible, sinon la langue de repli."""
    if locale:
        short = locale.split("-")[0].split("_")[0].lower()
        if short in available_locales():
            return short
    return FALLBACK


def best_match(accept_language: str | None) -> str:
    """Première langue disponible dans un en-tête Accept-Language."""
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip()
        if code and normalize(code) == code.split("-")[0].lower():
            return normalize(code)
    return FALLBACK


def translate(key: str, locale: str, **params: object) -> str:
    text = catalog(normalize(locale)).get(key) or catalog(FALLBACK).get(key) or key
    return text.format(**params) if params else text
