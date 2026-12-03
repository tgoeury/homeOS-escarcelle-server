"""Sauvegardes (création, rétention, restauration), ligne de commande et dashboard."""

import tarfile
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from escarcelle.cli import main
from escarcelle.config import Settings
from escarcelle.jobs.backup import PREFIX, SUFFIX, create_backup, prune, restore, seconds_until
from tests.conftest import Phone


def test_backup_and_restore(client: TestClient, phone: Phone, settings: Settings) -> None:
    client.post("/api/v1/persons", json={"name": "Avant"}, headers=phone.headers)
    (settings.attachments_dir / "piece").write_bytes(b"%PDF-1.7")
    archive = create_backup(settings)
    assert archive.stat().st_mode & 0o077 == 0
    with tarfile.open(archive) as tar:
        assert {"escarcelle.db", "attachments/piece"} <= set(tar.getnames())

    client.post("/api/v1/persons", json={"name": "Après"}, headers=phone.headers)
    client.app.state.database.engine.dispose()  # type: ignore[attr-defined]
    restore(settings, archive)
    with TestClient(client.app) as restarted:
        names = [
            p["data"]["name"]
            for p in restarted.get("/api/v1/persons", headers=phone.headers).json()
        ]
    assert names == ["Avant"]
    assert list(settings.data_dir.glob("escarcelle.db.avant-restauration-*"))


def test_retention(settings: Settings) -> None:
    settings.backups_dir.mkdir(parents=True)
    now = datetime(2026, 11, 24, 3, 0)
    for days in range(120):
        for hour in (3, 15):  # deux sauvegardes par jour
            stamp = now - timedelta(days=days) + timedelta(hours=hour - 3)
            (settings.backups_dir / f"{PREFIX}{stamp:%Y%m%d-%H%M%S}{SUFFIX}").touch()
    (settings.backups_dir / "autre-fichier.txt").touch()
    prune(settings)
    kept = sorted(p.name for p in settings.backups_dir.glob(f"{PREFIX}*"))
    assert len(kept) == 14 + 8
    assert f"{PREFIX}20261124-150000{SUFFIX}" in kept  # la plus récente du jour
    assert f"{PREFIX}20261124-030000{SUFFIX}" not in kept
    assert (settings.backups_dir / "autre-fichier.txt").exists()


def test_seconds_until() -> None:
    assert seconds_until(3, datetime(2026, 11, 24, 2, 0)) == 3600
    assert seconds_until(3, datetime(2026, 11, 24, 3, 0)) == 24 * 3600


def test_cli_pair_and_backup(settings: Settings, monkeypatch: object, capsys: object) -> None:
    import pytest

    mp: pytest.MonkeyPatch = monkeypatch  # type: ignore[assignment]
    mp.setenv("ESCARCELLE_DATA_DIR", str(settings.data_dir))
    assert main(["pair"]) == 0
    assert main(["backup"]) == 0
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "Code d'appairage : " in out and "Sauvegarde : " in out


def test_dashboard_pages(client: TestClient, phone: Phone) -> None:
    home = client.get("/")
    assert home.status_code == 200 and "Escarcelle" in home.text and 'lang="fr"' in home.text
    page = client.post("/appairage")
    assert page.status_code == 200 and "<svg" in page.text
    assert "http://testserver" in page.text
    devices = client.get("/appareils")
    assert "Téléphone A" in devices.text
    assert client.get("/static/escarcelle.css").status_code == 200
    assert client.get("/api/openapi.json").json()["info"]["title"] == "Escarcelle"
