"""Réglages techniques, lus dans les variables d'environnement ESCARCELLE_* (ADR-014, ADR-026)
puis dans le `config.yml` posé par le portail homeOS (ADR-055).

Les réglages métier (devise, partage, seuils…) vivent en base et se modifient depuis le
dashboard ; seuls restent ici ceux qu'il faut connaître avant d'ouvrir la base.

Ordre de priorité : valeurs passées au constructeur, puis environnement (`ESCARCELLE_*`,
posé par le compose : adresse publique, MQTT…), puis `.env`, puis `config.yml`
(`HOMEOS_CONFIG_FILE`, sinon `/app/config/config.yml`), puis les défauts ci-dessous.
Le `config.yml` ne porte que les réglages d'installation de `YAML_KEYS`.
"""

from functools import cached_property
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, ValidationError, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from escarcelle.homeos_config import ConfigError, config_path, load_config

# Réglages modifiables depuis l'installateur du portail (config.yml). Les réglages de
# déploiement (dossier de données, port, adresse publique, MQTT…) restent dans
# l'environnement, posé par la fiche du catalogue.
YAML_KEYS = frozenset(
    {
        "timezone",
        "log_level",
        "backup_enabled",
        "backup_hour",
        "backup_keep_daily",
        "backup_keep_weekly",
        "dashboard_pin",
        "apk_mirror_enabled",
        "apk_check_hours",
        "github_token",
    }
)


def read_config_file() -> dict[str, Any]:
    """Contenu du config.yml ({} s'il est absent, avec un avertissement) ; ConfigError
    si le YAML est invalide ou porte une clé inconnue."""
    path = config_path()
    data: dict[str, Any] = load_config({}, path=path)
    unknown = sorted(str(k) for k in data if k not in YAML_KEYS)
    if unknown:
        lines = "\n".join(f"  {key} : clé inconnue" for key in unknown)
        raise ConfigError(
            f"{path} : config invalide\n{lines}\n  (clés permises : {', '.join(sorted(YAML_KEYS))})"
        )
    return data


class YamlConfigSource(PydanticBaseSettingsSource):
    """config.yml du portail homeOS, comme source de réglages (après l'environnement)."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self.data = read_config_file()

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self.data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self.data)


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

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            YamlConfigSource(settings_cls),
            file_secret_settings,
        )

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"fuseau horaire inconnu : {value}") from None
        return value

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


def load_settings() -> Settings:
    """Réglages du serveur ; ConfigError (message en français, clé en tête de ligne) si
    config.yml ou une variable ESCARCELLE_* est invalide : la ligne de commande l'affiche
    sans trace Python."""
    try:
        return Settings()
    except ValidationError as exc:
        lines = []
        for error in exc.errors():
            key = ".".join(str(part) for part in error["loc"]) or "(racine)"
            value = error.get("input")
            shown = f"« {value} » : " if isinstance(value, str | int | float | bool) else ""
            message = str(error["msg"]).removeprefix("Value error, ")
            lines.append(f"  {key} : {shown}{message}")
        raise ConfigError(
            f"réglages invalides (config.yml {config_path()} ou variables ESCARCELLE_*)\n"
            + "\n".join(lines)
        ) from None
