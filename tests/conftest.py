"""Fixtures : un serveur neuf par test (base SQLite dans un dossier temporaire)."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from escarcelle import profiles
from escarcelle.app import create_app
from escarcelle.config import Settings
from escarcelle.db.session import Database
from escarcelle.services.pairing import create_code


@pytest.fixture(autouse=True)
def homeos_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pas de config.yml ni de portail homeOS, sauf si le test les pose lui-même."""
    monkeypatch.setenv("HOMEOS_CONFIG_FILE", str(tmp_path / "config" / "config.yml"))
    monkeypatch.delenv("HOMEOS_PORTAL_URL", raising=False)
    profiles.clear_cache()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", backup_enabled=False, require_token=True)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings, background=False)) as c:
        yield c


def database(client: TestClient) -> Database:
    db: Database = client.app.state.database  # type: ignore[attr-defined]
    return db


def pair(client: TestClient, name: str = "Téléphone") -> dict[str, Any]:
    """Appaire un téléphone ; renvoie la réponse de /pairing/claim (dont le jeton)."""
    with database(client).session() as session:
        code = create_code(session).code
    response = client.post("/api/v1/pairing/claim", json={"code": code, "device_name": name})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


class Phone:
    """Téléphone simulé : son jeton, son curseur de synchro, sa copie locale des objets."""

    def __init__(self, client: TestClient, name: str) -> None:
        self.client = client
        claim = pair(client, name)
        self.device_id: str = claim["device_id"]
        self.headers = {"Authorization": f"Bearer {claim['token']}"}
        self.cursor = 0
        self.store: dict[tuple[str, str], dict[str, Any]] = {}

    def sync(self, changes: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
        body = {"since_revision": self.cursor, "changes": changes or [], **extra}
        response = self.client.post("/api/v1/sync", json=body, headers=self.headers)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        for item in result["changes"]:
            self.store[(item["entity"], item["id"])] = item
        self.cursor = result["revision"]
        return result

    def sync_all(self, **extra: Any) -> None:
        while self.sync(**extra)["has_more"]:
            pass

    def get(self, path: str, **params: Any) -> Any:
        response = self.client.get(f"/api/v1{path}", params=params, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def live(self, entity: str) -> list[dict[str, Any]]:
        return [
            v for (e, _), v in self.store.items() if e == entity and not v["meta"]["deleted_at"]
        ]


@pytest.fixture
def phone(client: TestClient) -> Phone:
    return Phone(client, "Téléphone A")


@pytest.fixture
def auth(phone: Phone) -> dict[str, str]:
    return phone.headers
