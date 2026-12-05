"""Réglages techniques, lus dans les variables d'environnement ESCARCELLE_* (ADR-014, ADR-026).

Les réglages métier (devise, partage, seuils…) vivent en base et se modifient depuis le
dashboard ; seuls restent ici ceux qu'il faut connaître avant d'ouvrir la base.
"""

from functools import cached_property
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ESCARCELLE_", env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    host: str = "0.0.0.0"
    port: int = 8100
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    # Fuseau du foyer : heure des sauvegardes, affichage des heures dans le dashboard.
    timezone: str = "Europe/Paris"
    # Adresse annoncée aux téléphones si le foyer n'en a pas défini (ex. http://192.168.1.19:8100).
    public_url: str | None = None
    # Exiger le jeton d'appareil sur l'API. Ne désactiver que pour le développement.
    require_token: bool = True
    # Sauvegardes (ADR-015)
    backup_enabled: bool = True
    backup_hour: int = Field(default=3, ge=0, le=23)
    backup_keep_daily: int = Field(default=14, ge=1)
    backup_keep_weekly: int = Field(default=8, ge=0)
    # Code PIN facultatif du dashboard (ADR-039) : vide = dashboard ouvert sur le réseau local.
    dashboard_pin: str | None = None
    # Pièces jointes (ADR-021)
    attachment_max_bytes: int = 10 * 1024 * 1024
    # Annonce au portail homeOS (registre MQTT, cf. portal/README.md). Vide = pas
    # d'annonce : sur le NAS, hors de l'écosystème, Escarcelle n'en a pas besoin.
    mqtt_host: str | None = None
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    # Mise à jour de l'appli Android (ADR-047) : le serveur copie le dernier APK publié sur
    # GitHub Releases et le sert aux téléphones sur le réseau local.
    apk_mirror_enabled: bool = True
    apk_github_repo: str = "tgoeury/homeos-escarcelle-android"
    apk_check_hours: int = Field(default=6, ge=1)
    # Facultatif : sans jeton, l'API GitHub accepte 60 requêtes par heure, bien assez.
    github_token: str | None = None

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @cached_property
    def database_path(self) -> Path:
        return self.data_dir / "escarcelle.db"

    @cached_property
    def attachments_dir(self) -> Path:
        return self.data_dir / "attachments"

    @cached_property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @cached_property
    def apk_dir(self) -> Path:
        return self.data_dir / "apk"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.attachments_dir, self.backups_dir):
            path.mkdir(parents=True, exist_ok=True)
