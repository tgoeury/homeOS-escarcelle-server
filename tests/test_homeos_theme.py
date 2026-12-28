"""Thème homeOS : la copie de la charte graphique homeOS est intacte et branchée.

La charte de référence vit hors de ce dépôt (homeOS/prod/homeos_theme) ; son sync.py
copie ses fichiers sous static/homeos/ et écrit homeos-theme.lock.json. Ces tests refusent
une copie retouchée à la main et un jeton --hos-* utilisé ici mais absent de la charte
(renommé ou supprimé lors d'une mise à jour).
"""

import hashlib
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/escarcelle/web/static"
LOCK = json.loads((ROOT / "homeos-theme.lock.json").read_text())


def test_charte_copy_is_untouched() -> None:
    assert LOCK["files"], "verrou vide : relancer sync.py dans la charte homeOS"
    for rel, digest in LOCK["files"].items():
        path = ROOT / rel
        assert path.is_file(), f"{rel} manquant : relancer sync.py dans la charte homeOS"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, (
            f"{rel} a été modifié dans ce dépôt : modifier la charte homeOS puis lancer sync.py"
        )


def test_theme_uses_only_existing_tokens() -> None:
    tokens_css = (STATIC / "homeos/homeos-tokens.css").read_text()
    defined = set(re.findall(r"(--hos-[a-z0-9-]+)\s*:", tokens_css))
    used = set(re.findall(r"var\((--hos-[a-z0-9-]+)", (STATIC / "theme-homeos.css").read_text()))
    assert used, "theme-homeos.css n'utilise aucun jeton de la charte"
    assert used <= defined, f"jetons absents de la charte : {sorted(used - defined)}"


def test_fonts_declared_by_charte_are_shipped() -> None:
    tokens_css = (STATIC / "homeos/homeos-tokens.css").read_text()
    for url in re.findall(r"url\('([^']+)'\)", tokens_css):
        assert (STATIC / "homeos" / url).is_file(), url


def test_homeos_theme_offered_and_served(client: TestClient) -> None:
    page = client.get("/").text
    assert '<option value="homeos">' in page
    for css in ("homeos/homeos-tokens.css", "escarcelle.css", "theme-homeos.css"):
        assert f"/static/{css}?v=" in page
    # La charte se charge avant le CSS d'Escarcelle, le thème homeOS après lui.
    assert (
        page.index("homeos-tokens.css")
        < page.index("escarcelle.css")
        < page.index("theme-homeos.css")
    )
    for path in ("homeos/homeos-tokens.css", "theme-homeos.css", "homeos/fonts/rajdhani-600.woff2"):
        assert client.get(f"/static/{path}").status_code == 200, path


def test_cozy_themes_match_charte_and_are_served(client: TestClient) -> None:
    """Chaque thème douillet proposé existe dans la charte et dans theme-douillets.css."""
    from escarcelle.profiles import COZY_THEMES

    charte = (STATIC / "homeos/homeos-themes.css").read_text()
    ours = (STATIC / "theme-douillets.css").read_text()
    page = client.get("/").text
    for theme in COZY_THEMES:
        assert f'[data-theme="{theme}"]' in charte and f'[data-theme="{theme}"]' in ours, theme
        assert f'<option value="{theme}">' in page
    used = set(re.findall(r"var\((--hos-[a-z0-9-]+)", ours))
    tokens = (STATIC / "homeos/homeos-tokens.css").read_text()
    assert used <= set(re.findall(r"(--hos-[a-z0-9-]+)\s*:", tokens))
    for path in ("homeos/homeos-themes.css", "theme-douillets.css", "homeos/fonts/alegreya.woff2"):
        assert client.get(f"/static/{path}").status_code == 200, path
