# homeos_announce v2
# ──────────────────────────────────────────────────────────────────────────────
# Annonce d'un service homeOS au portail, via le registre MQTT.
#
# Référence : portal/sdk/homeos_announce.py. Ce fichier est COPIÉ tel quel dans
# chaque service (comme theme.py / data_cache.py) : ne pas le modifier sur
# place. Corriger la référence, incrémenter la version de la 1re ligne, puis
# recopier partout.
#
# Dépendances : stdlib + paho-mqtt (1.6 ou 2.x).
#
#   from homeos_announce import announce, publish_event
#   announce("main_dashboard", "Main Dashboard", port=8050,
#            description="Temps réel", category="dashboard", icon="gauge",
#            order=10, version=APP_VERSION)
#   publish_event("main_dashboard", "refresh", "error", "API météo injoignable")
#
# Protocole (détail dans portal/README.md) :
#   homeos-registry/<id>/info    retenu  fiche JSON
#   homeos-registry/<id>/state   retenu  online | stopped | offline (Last Will)
#   homeos-events/<id>/<tâche>   retenu  résultat de la dernière exécution d'une
#                                tâche : {service, task, state (ok | error),
#                                message, at (ISO 8601 avec décalage), details}
#
# Variables d'environnement (priment sur les arguments) :
#   HOMEOS_ANNOUNCE=0          désactive l'annonce (tests, dev)
#   HOMEOS_MQTT_HOST / _PORT / _USERNAME / _PASSWORD
#   HOMEOS_PUBLIC_HOST         IP/nom LAN de la machine, pour construire health_url
#   HOMEOS_HOST_LABEL          machine logique : "rpi", "yoga", "nas"…
#   HOMEOS_PUBLIC_URL          lien complet vers le service (sinon construit
#                              par le portail : http://<hostname>:<port>/)
# ──────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import uuid
from datetime import UTC, datetime
from types import FrameType
from typing import Any

import paho.mqtt.client as mqtt

SDK_VERSION = "2"
TOPIC_ROOT = "homeos-registry"
EVENT_ROOT = "homeos-events"
EVENT_STATES = ("ok", "error")
KEEPALIVE = 30  # Last Will publié ~1,5 × KEEPALIVE après la perte du client

log = logging.getLogger("homeos_announce")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_announcers: dict[str, Announcer] = {}
_lock = threading.Lock()


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _guess_ip(target_host: str, target_port: int) -> str | None:
    """IP locale de l'interface qui mène au broker (aucun paquet envoyé).
    Dans un conteneur sur homeos-net, c'est l'IP du conteneur sur ce réseau :
    joignable par le portail s'il est sur le même réseau Docker."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_host, target_port))
            return str(s.getsockname()[0])
    except OSError:
        return None


class Announcer:
    def __init__(
        self,
        service_id: str,
        info: dict[str, Any],
        mqtt_host: str,
        mqtt_port: int,
        username: str | None,
        password: str | None,
        topic_root: str = TOPIC_ROOT,
    ) -> None:
        self.service_id = service_id
        self.info = info
        self.topic_info = f"{topic_root}/{service_id}/info"
        self.topic_state = f"{topic_root}/{service_id}/state"
        self.mqtt_host, self.mqtt_port = mqtt_host, mqtt_port
        self._stopped = False

        client_id = f"homeos-{service_id}-{uuid.uuid4().hex[:6]}"
        if hasattr(mqtt, "CallbackAPIVersion"):  # paho-mqtt 2.x
            self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        else:  # paho-mqtt 1.x
            self._client = mqtt.Client(client_id=client_id)
        if username:
            self._client.username_pw_set(username, password)
        # Le broker publie "offline" à notre place si la connexion meurt
        # sans déconnexion propre (crash, kill -9, coupure réseau).
        self._client.will_set(self.topic_state, "offline", qos=1, retain=True)
        self._client.reconnect_delay_set(min_delay=2, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect

    def start(self) -> Announcer:
        self._client.connect_async(self.mqtt_host, self.mqtt_port, keepalive=KEEPALIVE)
        self._client.loop_start()  # thread paho, reconnexion automatique
        return self

    def update(self, **fields: Any) -> None:
        """Modifie la fiche (ex. nouvelle version) et la republie."""
        self.info.update({k: v for k, v in fields.items() if v is not None})
        self._client.publish(self.topic_info, json.dumps(self.info), qos=1, retain=True)

    def event(self, task: str, state: str, message: str = "", **details: Any) -> bool:
        """Publie le résultat d'une tâche sur homeos-events/<id>/<tâche> (retenu, QoS 1).

        Retenu : un abonné qui (re)démarre lit le dernier résultat ; il dédoublonne
        par `at`. Ne lève jamais ; False si la tâche ou l'état est invalide, ou si
        la publication échoue. Hors connexion, paho garde le message et l'envoie
        à la reconnexion."""
        if not _ID_RE.match(task or "") or state not in EVENT_STATES:
            log.warning("Événement homeOS ignoré : tâche %r ou état %r invalide", task, state)
            return False
        payload = {
            "service": self.service_id,
            "task": task,
            "state": state,
            "message": message,
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "details": details,
        }
        try:
            self._client.publish(f"{EVENT_ROOT}/{self.service_id}/{task}",
                                 json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
        except Exception as exc:
            log.warning("Événement homeOS %s/%s non publié : %s", self.service_id, task, exc)
            return False
        return True

    def stop(self) -> None:
        """Arrêt propre : publie "stopped" puis se déconnecte (sans Last Will)."""
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._client.is_connected():
                msg = self._client.publish(self.topic_state, "stopped", qos=1, retain=True)
                msg.wait_for_publish(timeout=2)
            self._client.disconnect()
        except Exception as exc:  # à l'arrêt, ne jamais lever
            log.debug("Arrêt annonce %s : %s", self.service_id, exc)
        finally:
            self._client.loop_stop()

    # ── Callbacks paho (signature compatible 1.x et 2.x) ─────────────────────

    def _on_connect(
        self, client: mqtt.Client, userdata: Any, flags: Any, rc: Any, properties: Any = None
    ) -> None:
        failed = getattr(rc, "is_failure", rc != 0)
        if failed:
            log.warning("Registre homeOS : connexion refusée par %s (rc=%s)", self.mqtt_host, rc)
            return
        # Republié à CHAQUE connexion : couvre un redémarrage du broker sans
        # persistance, et remplace le "offline" posé par un Last Will précédent.
        client.publish(self.topic_info, json.dumps(self.info), qos=1, retain=True)
        client.publish(self.topic_state, "online", qos=1, retain=True)
        log.info(
            "Annoncé au portail homeOS (%s via %s:%s)",
            self.service_id,
            self.mqtt_host,
            self.mqtt_port,
        )

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any) -> None:
        if not self._stopped:
            log.info("Registre homeOS : déconnecté du broker, reconnexion automatique")


def announce(
    service_id: str,
    name: str,
    *,
    port: int | None = None,
    health_path: str | None = "/health",
    health_url: str | None = None,
    url: str | None = None,
    description: str = "",
    category: str = "",
    icon: str = "",
    order: int = 100,
    version: str = "",
    host: str | None = None,
    mqtt_host: str | None = None,
    mqtt_port: int | None = None,
    mqtt_username: str | None = None,
    mqtt_password: str | None = None,
    install_sigterm: bool = True,
) -> Announcer | None:
    """Annonce le service et le maintient annoncé tant que le processus vit.

    Idempotent par service_id (un 2e appel renvoie l'annonceur existant).
    Ne lève jamais : un registre indisponible ne doit pas empêcher un service
    de démarrer. Retourne None si l'annonce est désactivée ou impossible.
    """
    if (_env("HOMEOS_ANNOUNCE") or "1").lower() in ("0", "false", "no", "off"):
        log.info("Annonce homeOS désactivée (HOMEOS_ANNOUNCE)")
        return None
    if not _ID_RE.match(service_id):
        log.error("service_id invalide pour le registre homeOS : %r", service_id)
        return None

    with _lock:
        if service_id in _announcers:
            return _announcers[service_id]
        try:
            m_host = _env("HOMEOS_MQTT_HOST") or mqtt_host or "localhost"
            m_port = int(_env("HOMEOS_MQTT_PORT") or mqtt_port or 1883)
            m_user = _env("HOMEOS_MQTT_USERNAME") or mqtt_username
            m_pass = _env("HOMEOS_MQTT_PASSWORD") or mqtt_password

            if port and health_path and not health_url:
                public = _env("HOMEOS_PUBLIC_HOST") or _guess_ip(m_host, m_port)
                if public:
                    health_url = f"http://{public}:{port}{health_path}"

            info = {
                "id": service_id,
                "name": name,
                "description": description,
                "category": category,
                "icon": icon,
                "order": order,
                "host": _env("HOMEOS_HOST_LABEL") or host or socket.gethostname(),
                "port": port,
                "url": _env("HOMEOS_PUBLIC_URL") or url,
                "health_url": health_url,
                "version": version,
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "sdk": SDK_VERSION,
            }
            info = {k: v for k, v in info.items() if v not in (None, "")}

            announcer = Announcer(service_id, info, m_host, m_port, m_user, m_pass).start()
        except Exception as exc:
            log.warning("Annonce homeOS impossible : %s", exc)
            return None
        _announcers[service_id] = announcer

    atexit.register(announcer.stop)
    if install_sigterm:
        _install_sigterm()
    return announcer


def publish_event(service_id: str, task: str, state: str, message: str = "",
                  **details: Any) -> bool:
    """Publie un événement avec l'annonceur déjà démarré pour service_id (announce).
    Sans annonceur (annonce désactivée ou impossible) : rien, False. Ne lève jamais."""
    with _lock:
        announcer = _announcers.get(service_id)
    if announcer is None:
        return False
    return announcer.event(task, state, message, **details)


def _install_sigterm() -> None:
    """`docker stop` envoie SIGTERM ; le gestionnaire par défaut de Python tue
    le processus SANS exécuter atexit, donc sans publier "stopped". On ne
    remplace que le gestionnaire par défaut : gunicorn et uvicorn installent
    déjà le leur, qui se termine proprement."""
    if threading.current_thread() is not threading.main_thread():
        return
    if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        return
    signal.signal(signal.SIGTERM, _exit_on_sigterm)


def _exit_on_sigterm(signum: int, frame: FrameType | None) -> None:
    sys.exit(0)  # déclenche atexit → Announcer.stop()


def stop_all() -> None:
    """Pour les arrêts pilotés (lifespan FastAPI) : publie "stopped" pour tous."""
    with _lock:
        for a in list(_announcers.values()):
            a.stop()
        _announcers.clear()
