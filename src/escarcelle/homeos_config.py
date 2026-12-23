# homeos_config v1
# ──────────────────────────────────────────────────────────────────────────────
# Config des services homeOS : lecture de config.yml (réglages métier), fusion
# avec les valeurs par défaut du service, validation par le JSON Schema de la
# fiche du catalogue, surcharges par l'environnement posé par le deployer.
#
# Référence : portal/sdk/homeos_config.py. Ce fichier est COPIÉ tel quel dans
# chaque service (comme homeos_announce.py) : ne pas le modifier sur place.
# Corriger la référence, incrémenter la version de la 1re ligne, puis recopier
# partout.
#
# Dépendances : stdlib + pyyaml ; jsonschema facultatif (sans lui, le schéma
# n'est pas vérifié, avec un avertissement).
#
#   from homeos_config import load_config, env_override, ConfigError
#
#   cfg = load_config(DEFAULTS, schema=SCHEMA)          # /app/config/config.yml
#   cfg = env_override(cfg, {"HOMEOS_MQTT_HOST": ("mqtt.host", str),
#                            "HOMEOS_MQTT_PORT": ("mqtt.port", int)})
#
# Cale pour un ancien `import config as CFG` : config.py devient un chargeur
#   to_module_globals(cfg, globals(), {"MQTT_BROKER_HOST": "mqtt.host", …})
#
# Fichier absent → défauts + avertissement (logger "homeos_config"), jamais
# d'exception. YAML invalide, racine qui n'est pas un dictionnaire, échec du
# schéma, variable d'environnement mal typée → ConfigError, dont le message
# (français) donne le chemin de la clé : « mqtt.port : … ».
#
# Variable d'environnement :
#   HOMEOS_CONFIG_FILE  chemin du config.yml (défaut /app/config/config.yml)
# Détail : portal/README.md, section « Config des services ».
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import copy
import logging
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

try:  # facultatif : validation du schéma seulement si installé
    import jsonschema as _jsonschema
except ImportError:  # pragma: no cover — dépend de l'environnement
    _jsonschema = None

SDK_VERSION = "1"
DEFAULT_PATH = Path("/app/config/config.yml")
ENV_VAR = "HOMEOS_CONFIG_FILE"

log = logging.getLogger("homeos_config")

_TRUE = {"1", "true", "yes", "on"}
_TYPE_NAMES = {
    "integer": "un entier",
    "number": "un nombre",
    "string": "une chaîne de caractères",
    "boolean": "un booléen (true / false)",
    "object": "un dictionnaire",
    "array": "une liste",
    "null": "vide (null)",
}
_MISSING = object()


class ConfigError(Exception):
    """Config invalide. Le message, en français, donne le chemin de la clé."""


def config_path() -> Path:
    """Chemin du config.yml : HOMEOS_CONFIG_FILE, sinon /app/config/config.yml."""
    value = os.environ.get(ENV_VAR, "").strip()
    return Path(value) if value else DEFAULT_PATH


# ── fusion ────────────────────────────────────────────────────────────────────

def _deep_merge(base: dict, override: Mapping) -> dict:
    """Nouveau dict : `base` ← `override`. Les dicts sont fusionnés clé par clé,
    toute autre valeur (listes comprises) est remplacée."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


# ── validation ────────────────────────────────────────────────────────────────

def _fmt(value: Any) -> str:
    text = value if isinstance(value, str) else repr(value)
    if len(text) > 60:
        text = text[:57] + "…"
    return f"« {text} »"


def _key_path(parts) -> str:
    return ".".join(str(p) for p in parts) or "(racine)"


def _type_name(t: Any) -> str:
    if isinstance(t, list):
        return " ou ".join(_TYPE_NAMES.get(x, str(x)) for x in t)
    return _TYPE_NAMES.get(t, str(t))


def _describe(error) -> list[tuple[str, str]]:
    """(chemin, message français) pour une erreur jsonschema."""
    path = list(error.absolute_path)
    kind, expected, value = error.validator, error.validator_value, error.instance
    if kind == "additionalProperties" and isinstance(value, Mapping):
        props = error.schema.get("properties", {})
        patterns = list(error.schema.get("patternProperties", {}))
        extras = [k for k in value if k not in props
                  and not any(re.search(p, str(k)) for p in patterns)]
        if extras:
            return [(_key_path(path + [k]), "clé inconnue") for k in extras]
    if kind == "required" and isinstance(value, Mapping):
        missing = [k for k in expected if k not in value]
        if missing:
            return [(_key_path(path + [k]), "clé obligatoire absente") for k in missing]
    if kind == "type":
        msg = f"{_fmt(value)} n'est pas {_type_name(expected)}"
    elif kind == "enum":
        msg = f"{_fmt(value)} n'est pas autorisé (choix : {', '.join(map(str, expected))})"
    elif kind == "const":
        msg = f"{_fmt(value)} : seule valeur permise {_fmt(expected)}"
    elif kind == "minimum":
        msg = f"{_fmt(value)} doit être ≥ {expected}"
    elif kind == "maximum":
        msg = f"{_fmt(value)} doit être ≤ {expected}"
    elif kind == "exclusiveMinimum":
        msg = f"{_fmt(value)} doit être > {expected}"
    elif kind == "exclusiveMaximum":
        msg = f"{_fmt(value)} doit être < {expected}"
    elif kind == "minLength":
        msg = f"{_fmt(value)} : au moins {expected} caractère(s)"
    elif kind == "maxLength":
        msg = f"{_fmt(value)} : au plus {expected} caractère(s)"
    elif kind == "pattern":
        msg = f"{_fmt(value)} ne respecte pas le format attendu ({expected})"
    elif kind == "minItems":
        msg = f"au moins {expected} élément(s)"
    elif kind == "maxItems":
        msg = f"au plus {expected} élément(s)"
    else:
        msg = f"valeur invalide {_fmt(value)} ({error.message})"
    return [(_key_path(path), msg)]


def _validate(cfg: dict, schema: dict, source: Path) -> None:
    if _jsonschema is None:
        log.warning("jsonschema absent : %s n'est pas vérifié contre le schéma", source)
        return
    try:
        cls = _jsonschema.validators.validator_for(schema)
        cls.check_schema(schema)
    except _jsonschema.SchemaError as exc:
        raise ConfigError(f"schéma de config invalide (erreur du service) : {exc.message}") from None
    errors = sorted(cls(schema).iter_errors(cfg), key=lambda e: [str(p) for p in e.absolute_path])
    if not errors:
        return
    lines = [f"  {key} : {msg}" for err in errors for key, msg in _describe(err)]
    raise ConfigError(f"{source} : config invalide\n" + "\n".join(lines))


# ── API ───────────────────────────────────────────────────────────────────────

def load_config(defaults: dict, *, path: Path | None = None,
                schema: dict | None = None) -> dict:
    """Défauts ← config.yml (fusion profonde), validés par `schema` si jsonschema
    est installé. Fichier absent : copie des défauts + avertissement.
    ConfigError : YAML invalide, racine non-dictionnaire, échec du schéma."""
    source = Path(path) if path is not None else config_path()
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        log.warning("Config %s absente : valeurs par défaut du service", source)
        return copy.deepcopy(defaults)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{source} : lecture impossible ({exc})") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" ligne {mark.line + 1}, colonne {mark.column + 1}" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc)
        raise ConfigError(f"{source} : YAML invalide{where} : {problem}") from None
    if data is None:  # fichier vide ou seulement des commentaires
        data = {}
    if not isinstance(data, Mapping):
        raise ConfigError(f"{source} : la racine doit être un dictionnaire "
                          f"(clé: valeur), pas {_type_name(_json_type(data))}")
    cfg = _deep_merge(defaults, data)
    if schema is not None:
        _validate(cfg, schema, source)
    return cfg


def _json_type(value: Any) -> str:
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"


def _convert(raw: str, kind: Callable[[str], Any]) -> Any:
    if kind is bool:
        return raw.strip().lower() in _TRUE
    return kind(raw.strip()) if kind in (int, float) else kind(raw)


def env_override(cfg: dict, mapping: dict[str, tuple[str, type]]) -> dict:
    """Nouveau dict où chaque variable d'environnement présente (et non vide)
    remplace la clé pointée, convertie au type donné (bool : 1/true/yes/on → True,
    tout le reste → False). Les dictionnaires intermédiaires manquants sont créés.
    Ex. {"HOMEOS_MQTT_HOST": ("mqtt.host", str), "HOMEOS_MQTT_PORT": ("mqtt.port", int)}"""
    out = copy.deepcopy(cfg)
    for var, (dotted, kind) in mapping.items():
        raw = os.environ.get(var)
        if raw is None or raw == "":
            continue
        try:
            value = _convert(raw, kind)
        except (TypeError, ValueError):
            name = {int: "un entier", float: "un nombre"}.get(kind, getattr(kind, "__name__", kind))
            raise ConfigError(f"{dotted} : {var}={_fmt(raw)} n'est pas {name}") from None
        parts = dotted.split(".")
        node = out
        for i, part in enumerate(parts[:-1]):
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise ConfigError(f"{dotted} : {var} ne peut pas s'appliquer, "
                                  f"{'.'.join(parts[:i + 1])} n'est pas un dictionnaire")
            node = child
        node[parts[-1]] = value
    return out


def _lookup(cfg: Mapping, dotted: str) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return _MISSING
        node = node[part]
    return node


def to_module_globals(cfg: dict, namespace: dict, mapping: dict[str, str]) -> None:
    """Pose `NOM = valeur` dans `namespace` (en général globals() d'un config.py)
    d'après {"MQTT_BROKER_HOST": "mqtt.host", …}. Cale pour le code qui fait
    `import config as CFG`. ConfigError si une clé pointée n'existe pas."""
    for name, dotted in mapping.items():
        value = _lookup(cfg, dotted)
        if value is _MISSING:
            raise ConfigError(f"{dotted} : clé absente de la config (constante {name})")
        namespace[name] = value
