"""Intégration homeOS : config.yml, profils du portail, thème par défaut (ADR-055)."""

import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from escarcelle import cli, homeos_profiles
from escarcelle.app import create_app
from escarcelle.config import YAML_KEYS, Settings, load_settings
from escarcelle.homeos_config import ConfigError
from tests.conftest import Phone

API = "/api/v1"
PORTAL = "http://portail.test"
PROFILES: list[dict[str, Any]] = [
    {
        "id": "thomas",
        "pseudo": "Thomas",
        "color": "#ff2a6d",
        "prefs": {"global": {"theme": "clair"}},
    },
    {"id": "zoe", "pseudo": "Zoé", "color": "#39ff14", "prefs": {"global": {"theme": "homeos"}}},
    {"id": "sam", "pseudo": "Sam", "color": "#00e5ff", "prefs": {"global": {}}},
]


def write_config(text: str) -> Path:
    path = Path(os.environ["HOMEOS_CONFIG_FILE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── config.yml ───────────────────────────────────────────────────────────────────────────
def test_yaml_config_source(monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(
        "# réglages d'installation\n"
        "timezone: America/Montreal\n"
        "backup_hour: 5\n"
        "backup_keep_daily: 7\n"
        "dashboard_pin: ''\n"
    )
    monkeypatch.setenv("ESCARCELLE_BACKUP_HOUR", "4")  # l'environnement prime
    settings = load_settings()
    assert settings.timezone == "America/Montreal"
    assert settings.backup_keep_daily == 7
    assert settings.backup_hour == 4
    assert settings.dashboard_pin == ""
    # Les réglages passés explicitement priment aussi (tests, outils).
    assert Settings(backup_keep_daily=3).backup_keep_daily == 3


def test_starts_without_config(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        loaded = load_settings()
    assert loaded.backup_hour == 3 and loaded.timezone == "Europe/Paris"
    assert "config.yml" in caplog.text
    with TestClient(create_app(settings, background=False)) as client:
        assert client.get("/health").status_code == 200


def test_bad_config_message(capsys: pytest.CaptureFixture[str]) -> None:
    write_config("backup_hour: 3\nmqtt_host: 192.168.1.19\n")  # réglage de déploiement
    with pytest.raises(ConfigError, match="mqtt_host"):
        load_settings()
    write_config("backup_hour: abc\n")
    with pytest.raises(ConfigError, match="backup_hour"):
        load_settings()
    write_config("backup_hour: [\n")
    with pytest.raises(ConfigError):
        load_settings()

    write_config("backup_hour: 42\n")
    assert cli.main(["migrate"]) == 2
    err = capsys.readouterr().err
    assert "backup_hour" in err and "Traceback" not in err


# ── profils homeOS ───────────────────────────────────────────────────────────────────────
@pytest.fixture
def portal(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Portail simulé : les fonctions du SDK sont remplacées ; renvoie les créations."""
    monkeypatch.setenv("HOMEOS_PORTAL_URL", PORTAL)
    created: list[tuple[str, str]] = []

    def get_profile(pid: str) -> dict[str, Any] | None:
        return next((p for p in PROFILES if p["id"] == pid), None)

    def create_profile(pseudo: str, *, created_by: str, **_: Any) -> dict[str, Any] | None:
        if any(p["pseudo"].casefold() == pseudo.casefold() for p in PROFILES):
            return None  # 409 : pseudo pris
        created.append((pseudo, created_by))
        return {"id": f"profil-{len(created)}", "pseudo": pseudo, "prefs": {"global": {}}}

    monkeypatch.setattr(homeos_profiles, "list_profiles", lambda: list(PROFILES))
    monkeypatch.setattr(homeos_profiles, "get_profile", get_profile)
    monkeypatch.setattr(homeos_profiles, "create_profile", create_profile)
    return created


def new_person(client: TestClient, auth: dict[str, str], name: str, **extra: Any) -> str:
    response = client.post(f"{API}/persons", json={"name": name, **extra}, headers=auth)
    assert response.status_code == 201, response.text
    person_id: str = response.json()["id"]
    return person_id


def person(client: TestClient, auth: dict[str, str], pid: str) -> dict[str, Any]:
    data: dict[str, Any] = client.get(f"{API}/persons/{pid}", headers=auth).json()["data"]
    return data


def test_link_person_to_profile(client: TestClient, phone: Phone, portal: Any) -> None:
    alex = new_person(client, phone.headers, "Alex")
    page = client.get("/parametres").text
    assert 'value="thomas"' in page and "Thomas" in page

    r = client.post(
        f"/parametres/personnes/{alex}/profil",
        data={"profile_id": "thomas"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert person(client, phone.headers, alex)["homeos_profile_id"] == "thomas"

    # Le lien part vers les téléphones par la synchro…
    phone.sync_all()
    synced = next(p for p in phone.live("person") if p["id"] == alex)
    assert synced["data"]["homeos_profile_id"] == "thomas"
    # … et un téléphone d'une version antérieure, qui ne connaît pas le champ, ne l'efface pas.
    r = client.put(f"{API}/persons/{alex}", json={"name": "Alexandre"}, headers=phone.headers)
    assert r.status_code == 200, r.text
    assert person(client, phone.headers, alex)["homeos_profile_id"] == "thomas"
    # Le formulaire « personne » du dashboard ne l'efface pas non plus.
    client.post("/parametres/personnes", data={"id": alex, "name": "Alex", "active": "on"})
    assert person(client, phone.headers, alex)["homeos_profile_id"] == "thomas"

    client.post(f"/parametres/personnes/{alex}/profil", data={"profile_id": ""})
    assert person(client, phone.headers, alex)["homeos_profile_id"] is None

    # L'appli Android trouve l'adresse du portail auprès du serveur.
    assert client.get("/health").json()["homeos_portal_url"] == PORTAL


def test_create_profile_from_dashboard(
    client: TestClient, auth: dict[str, str], portal: list[tuple[str, str]]
) -> None:
    lea = new_person(client, auth, "Léa")
    r = client.post(f"/parametres/personnes/{lea}/profil/creer", follow_redirects=False)
    assert r.status_code == 303 and "err=" not in r.headers["location"]
    assert portal == [("Léa", "escarcelle")]
    assert person(client, auth, lea)["homeos_profile_id"] == "profil-1"

    # Pseudo déjà pris sur le portail : message, aucun lien.
    other = new_person(client, auth, "Thomas")
    r = client.post(f"/parametres/personnes/{other}/profil/creer", follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert person(client, auth, other)["homeos_profile_id"] is None


def test_profile_linked_twice_refused(client: TestClient, phone: Phone, portal: Any) -> None:
    a = new_person(client, phone.headers, "A", homeos_profile_id="thomas")
    b = new_person(client, phone.headers, "B")

    r = client.put(
        f"{API}/persons/{b}",
        json={"name": "B", "homeos_profile_id": "thomas"},
        headers=phone.headers,
    )
    assert r.status_code == 422 and "déjà lié" in r.text

    result = phone.sync(
        [
            {
                "entity": "person",
                "id": b,
                "op": "upsert",
                "updated_at": "2099-01-01T00:00:00Z",
                "data": {"name": "B", "homeos_profile_id": "thomas"},
            }
        ]
    )
    assert result["results"][0]["status"] == "invalid"

    r = client.post(
        f"/parametres/personnes/{b}/profil", data={"profile_id": "thomas"}, follow_redirects=False
    )
    assert "err=" in r.headers["location"]
    assert person(client, phone.headers, b)["homeos_profile_id"] is None

    # Une personne supprimée libère son profil.
    assert client.delete(f"{API}/persons/{a}", headers=phone.headers).status_code == 204
    r = client.put(
        f"{API}/persons/{b}",
        json={"name": "B", "homeos_profile_id": "thomas"},
        headers=phone.headers,
    )
    assert r.status_code == 200, r.text


def test_theme_default_from_profile(client: TestClient, portal: Any) -> None:
    page = client.get("/", params={"hos_profile": "thomas"}).text
    assert 'data-profile-theme="light"' in page  # « clair » → thème clair d'Escarcelle
    assert "profile-picker.js" in page and 'data-service="escarcelle"' in page

    client.cookies.set("hos_profile", "zoe")
    assert 'data-profile-theme="homeos"' in client.get("/").text
    client.cookies.set("hos_profile", "sam")  # pas de thème choisi : rien d'imposé
    assert "data-profile-theme=" not in client.get("/").text
    client.cookies.clear()
    assert "data-profile-theme=" not in client.get("/").text


def test_page_renders_when_portal_down(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOMEOS_PORTAL_URL", "http://127.0.0.1:9")  # rien n'écoute
    client.cookies.set("hos_profile", "thomas")
    start = time.monotonic()
    for path in ("/", "/parametres", "/", "/parametres"):
        r = client.get(path)
        assert r.status_code == 200
        assert "data-profile-theme=" not in r.text
    assert time.monotonic() - start < 10
    assert client.get("/health").json()["homeos_portal_url"] == "http://127.0.0.1:9"


# ── fiche du catalogue homeOS ────────────────────────────────────────────────────────────
SERVER = Path(__file__).parents[1]
CATALOG_ENTRY = SERVER.parents[1] / "portal" / "app" / "catalog" / "escarcelle.yml"


def test_example_config_lists_every_key() -> None:
    example = yaml.safe_load((SERVER / "config.example.yml").read_text(encoding="utf-8"))
    assert set(example) == YAML_KEYS
    defaults = Settings()
    for key, value in example.items():
        expected = getattr(defaults, key)
        assert value == (expected if expected is not None else ""), key


@pytest.mark.skipif(not CATALOG_ENTRY.exists(), reason="dépôt du portail absent à côté")
def test_catalog_entry_matches() -> None:
    entry = yaml.safe_load(CATALOG_ENTRY.read_text(encoding="utf-8"))
    assert entry["config_default"] == (SERVER / "config.example.yml").read_text(encoding="utf-8")
    assert set(entry["config_schema"]["properties"]) == YAML_KEYS
    assert entry["ports"] == {"http": 8100}
