"""Escarcelle — serveur du budget partagé homeOS."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("escarcelle")
except PackageNotFoundError:  # exécution depuis les sources sans installation
    __version__ = "0.0.0"

# Version du contrat d'API : l'app refuse un serveur dont elle ne connaît pas la version
# (ADR-025). Toute rupture de compatibilité passe par un nouveau préfixe /api/v2.
API_VERSION = 1
