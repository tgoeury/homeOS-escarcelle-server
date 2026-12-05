"""Mise à jour de l'appli Android (ADR-047) : copie depuis GitHub, API, dashboard."""

import hashlib
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from escarcelle.config import Settings
from escarcelle.db.models import Device
from escarcelle.jobs import apk_mirror
from tests.conftest import Phone, database

APK = b"PK\x03\x04" + b"apk" * 1000
REPO = "https://api.github.com/repos/tgoeury/homeos-escarcelle-android/releases/latest"


def github(
    *,
    code: int = 11,
    name: str = "0.11.0",
    payload: bytes = APK,
    meta: dict[str, Any] | None = None,
    calls: list[str] | None = None,
) -> httpx.Client:
    """Client HTTP qui simule GitHub : une release avec l'APK et ses métadonnées."""
    metadata = {
        "application_id": apk_mirror.APPLICATION_ID,
        "version_code": code,
        "version_name": name,
        "sha256": hashlib.sha256(APK).hexdigest(),
        "size": len(APK),
        **(meta or {}),
    }
    release = {
        "tag_name": f"v{name}",
        "body": "Nouveau : mise à jour depuis l'appli.",
        "published_at": "2026-12-05T10:00:00Z",
        "html_url": f"https://github.com/x/releases/v{name}",
        "assets": [
            {"name": f"escarcelle-v{name}.apk", "browser_download_url": "https://dl/apk"},
            {"name": f"escarcelle-v{name}.json", "browser_download_url": "https://dl/json"},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        if url == REPO:
            return httpx.Response(200, json=release)
        if url == "https://dl/json":
            return httpx.Response(200, json=metadata)
        if url == "https://dl/apk":
            return httpx.Response(200, content=payload)
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def failing(exc: Callable[[httpx.Request], Exception]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc(request)

    return httpx.Client(transport=httpx.MockTransport(handler))


# ── Copie depuis GitHub ──────────────────────────────────────────────────────────────────
def test_refresh_copies_new_release(settings: Settings) -> None:
    result = apk_mirror.refresh(settings, github())
    assert result.ok and result.updated and result.version_name == "0.11.0"
    info = apk_mirror.current(settings)
    assert info is not None and info.version_code == 11
    assert info.path(settings).read_bytes() == APK
    assert info.notes.startswith("Nouveau")
    assert not list(settings.apk_dir.glob("*.part"))
    assert apk_mirror.last_status(settings)["error"] is None


def test_refresh_skips_same_version(settings: Settings) -> None:
    apk_mirror.refresh(settings, github())
    calls: list[str] = []
    result = apk_mirror.refresh(settings, github(calls=calls))
    assert result.ok and not result.updated
    assert "https://dl/apk" not in calls  # pas de nouveau téléchargement


def test_refresh_keeps_two_versions(settings: Settings) -> None:
    for code in (11, 12, 13):
        apk_mirror.refresh(settings, github(code=code, name=f"0.{code}.0"))
    kept = sorted(p.name for p in settings.apk_dir.glob("escarcelle-*.apk"))
    assert kept == ["escarcelle-12.apk", "escarcelle-13.apk"]
    info = apk_mirror.current(settings)
    assert info is not None and info.version_code == 13


def test_refresh_rejects_corrupted_apk(settings: Settings) -> None:
    result = apk_mirror.refresh(settings, github(payload=APK + b"x"))
    assert not result.ok and "corrompu" in (result.error or "")
    assert apk_mirror.current(settings) is None
    assert not list(settings.apk_dir.glob("escarcelle-*"))


def test_refresh_rejects_other_application(settings: Settings) -> None:
    result = apk_mirror.refresh(settings, github(meta={"application_id": "com.example"}))
    assert not result.ok and "autre application" in (result.error or "")
    assert apk_mirror.current(settings) is None


def test_refresh_network_error_keeps_served_version(settings: Settings) -> None:
    apk_mirror.refresh(settings, github())
    result = apk_mirror.refresh(settings, failing(lambda r: httpx.ConnectError("hors ligne")))
    assert not result.ok and "injoignable" in (result.error or "")
    assert apk_mirror.last_status(settings)["error"] == result.error
    info = apk_mirror.current(settings)
    assert info is not None and info.version_code == 11


# ── API des téléphones ───────────────────────────────────────────────────────────────────
def test_api_requires_token(client: TestClient) -> None:
    assert client.get("/api/v1/app/android").status_code == 401
    assert client.get("/api/v1/app/android/apk").status_code == 401


def test_api_without_apk(client: TestClient, phone: Phone) -> None:
    assert client.get("/api/v1/app/android", headers=phone.headers).status_code == 404
    assert client.get("/api/v1/app/android/apk", headers=phone.headers).status_code == 404


def test_api_serves_latest(client: TestClient, phone: Phone, settings: Settings) -> None:
    apk_mirror.refresh(settings, github())
    body = phone.get("/app/android")
    assert body["version_code"] == 11 and body["version_name"] == "0.11.0"
    assert body["sha256"] == hashlib.sha256(APK).hexdigest() and body["size"] == len(APK)
    response = client.get("/api/v1/app/android/apk", headers=phone.headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.android.package-archive"
    assert response.content == APK


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("android/11/0.11.0", (11, "0.11.0")),
        ("android/abc/0.11.0", (None, None)),
        ("n'importe quoi", (None, None)),
    ],
)
def test_app_version_header(
    client: TestClient, phone: Phone, header: str, expected: tuple[Any, Any]
) -> None:
    client.get("/api/v1/persons", headers={**phone.headers, "X-Escarcelle-App": header})
    with database(client).session() as session:
        device = session.get(Device, phone.device_id)
        assert device is not None
        assert (device.app_version_code, device.app_version_name) == expected


# ── Dashboard ────────────────────────────────────────────────────────────────────────────
def test_dashboard_page(client: TestClient, phone: Phone, settings: Settings) -> None:
    page = client.get("/application")
    assert page.status_code == 200 and "Aucune version" in page.text

    apk_mirror.refresh(settings, github())
    client.get(
        "/api/v1/persons", headers={**phone.headers, "X-Escarcelle-App": "android/10/0.10.0"}
    )
    page = client.get("/application")
    assert "0.11.0" in page.text and "<svg" in page.text  # QR code de téléchargement
    assert "0.10.0" in page.text and "En retard" in page.text
    assert "En retard" in client.get("/appareils").text

    download = client.get("/application/escarcelle.apk")
    assert download.status_code == 200 and download.content == APK


def test_dashboard_check_now(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = apk_mirror.refresh
    monkeypatch.setattr(apk_mirror, "refresh", lambda s: real(s, github()))
    response = client.post("/application/verifier", follow_redirects=False)
    assert response.status_code == 303 and "ok=apk_updated" in response.headers["location"]
    response = client.post("/application/verifier", follow_redirects=False)
    assert "ok=apk_checked" in response.headers["location"]

    monkeypatch.setattr(
        apk_mirror, "refresh", lambda s: real(s, failing(lambda r: httpx.ConnectError("x")))
    )
    response = client.post("/application/verifier", follow_redirects=True)
    assert "injoignable" in response.text


def test_latest_json_is_valid(settings: Settings) -> None:
    apk_mirror.refresh(settings, github())
    data = json.loads((settings.apk_dir / apk_mirror.LATEST).read_text(encoding="utf-8"))
    assert data["file"] == "escarcelle-11.apk"
