"""Dashboard (phase 5) : chaque page s'affiche, chaque formulaire écrit avec les règles de l'API."""

import re
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from escarcelle.app import create_app
from escarcelle.config import Settings
from tests.conftest import Phone

API = "/api/v1"


def lines(client: TestClient, auth: dict[str, str]) -> dict[str, str]:
    return {
        x["data"]["seed_key"]: x["id"]
        for x in client.get(f"{API}/budget-lines", headers=auth).json()
    }


@pytest.fixture
def seeded(client: TestClient, phone: Phone) -> dict[str, Any]:
    """Foyer de deux personnes, une limite, des opérations, un objectif, une échéance."""
    auth = phone.headers
    ids = lines(client, auth)
    a = client.post(f"{API}/persons", json={"name": "Alex"}, headers=auth).json()["id"]
    b = client.post(f"{API}/persons", json={"name": "Sam"}, headers=auth).json()["id"]
    today = date.today().isoformat()
    client.post(
        f"{API}/budget-limits",
        json={"budget_line_id": ids["food"], "period": "month", "amount": 50000},
        headers=auth,
    )
    for amount, payer in ((4250, a), (1990, b)):
        client.post(
            f"{API}/operations",
            json={
                "date": today,
                "direction": "out",
                "kind": "expense",
                "amount": amount,
                "origin": "Marché",
                "paid_by": payer,
                "allocations": [{"budget_line_id": ids["groceries"], "amount": amount}],
            },
            headers=auth,
        )
    goal = client.post(
        f"{API}/goals", json={"name": "Vacances", "target": 200000}, headers=auth
    ).json()["id"]
    bill = client.post(
        f"{API}/recurring",
        json={
            "name": "Électricité",
            "amount": 6400,
            "anchor_date": today,
            "budget_line_id": ids["energy"],
        },
        headers=auth,
    ).json()["id"]
    return {"lines": ids, "a": a, "b": b, "goal": goal, "bill": bill, "auth": auth}


PAGES = [
    "/",
    "/activite",
    "/activite?q=march&f=shared",
    "/operations/nouvelle",
    "/operations/nouvelle?nature=transfer_in",
    "/budgets",
    "/budgets?period=week&offset=-1",
    "/budgets/ligne/global",
    "/analyses",
    "/analyses?period=year",
    "/analyses?start=2026-01-01&end=2026-03-31",
    "/objectifs",
    "/factures",
    "/parametres",
    "/parametres/lignes",
    "/parametres/sauvegardes",
    "/parametres/conflits",
    "/appairage",
    "/appareils",
]


@pytest.mark.parametrize("path", PAGES)
def test_pages_render(client: TestClient, seeded: dict[str, Any], path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200, response.text[:2000]
    assert "<html" in response.text and "Escarcelle" in response.text


def test_nav_links_stay_in_dashboard(client: TestClient, seeded: dict[str, Any]) -> None:
    """Un nom de route API homonyme d'une page détournait le lien du menu vers /api/v1."""
    nav = client.get("/").text.split('<nav class="sidebar"', 1)[1].split("</nav>", 1)[0]
    hrefs = re.findall(r'href="([^"]+)"', nav)
    assert "/analyses" in [h.removeprefix("http://testserver") for h in hrefs]
    assert not [h for h in hrefs if "/api/v1" in h]


def test_detail_pages(client: TestClient, seeded: dict[str, Any]) -> None:
    op = client.get(f"{API}/operations", headers=seeded["auth"]).json()[0]["id"]
    for path in (
        f"/operations/{op}",
        f"/budgets/ligne/{seeded['lines']['food']}",
        f"/objectifs/{seeded['goal']}",
        f"/factures?edit={seeded['bill']}",
        f"/parametres/lignes?edit={seeded['lines']['pets']}",
    ):
        assert client.get(path).status_code == 200, path
    home = client.get("/").text
    assert "Alimentation" in home and "Électricité" in home  # à surveiller, prochaine échéance
    # Échéance rattachée à une ligne : segment « à venir » sur la barre, déduit du reste.
    assert "bar-planned" in home and "64\u00a0€ à venir" in home
    assert 'class="hero">373,60\u00a0€<' in home  # 500 € − 62,40 € dépensés − 64 € à venir
    # CSS et JS versionnés par leur contenu : une mise à jour n'est pas masquée par le cache.
    assert "escarcelle.css?v=" in home and "htmx.min.js?v=" in home
    nav = home[home.index('class="sidebar"') : home.index("sidebar-foot")]
    for label in ("Activité", "Budgets", "Objectifs", "Factures", "Analyses", "Paramètres"):
        assert f"<span>{label}</span>" in nav  # le menu liste toutes les pages


def test_operation_form_roundtrip(client: TestClient, seeded: dict[str, Any]) -> None:
    ids = seeded["lines"]
    form = {
        "nature": "expense",
        "date": date.today().isoformat(),
        "amount": "30,00",
        "origin": "Pharmacie",
        "line_0": ids["health"],
        "amount_0": "20",
        "line_1": ids["groceries"],
        "amount_1": "10",
        "paid_by": seeded["a"],
        "shared": "on",
        f"share_{seeded['a']}": "60",
        f"share_{seeded['b']}": "40",
    }
    r = client.post("/operations/enregistrer", data=form, follow_redirects=False)
    assert r.status_code == 303
    saved = next(
        o
        for o in client.get(f"{API}/operations", headers=seeded["auth"]).json()
        if o["data"]["origin"] == "Pharmacie"
    )
    assert saved["data"]["allocations"] == [
        {"budget_line_id": ids["health"], "amount": 2000},
        {"budget_line_id": ids["groceries"], "amount": 1000},
    ]
    assert {s["weight"] for s in saved["data"]["shares"]} == {60, 40}
    assert saved["meta"]["device_id"] == "dashboard"

    # Ventilation fausse : la page revient avec le message de l'API, rien n'est écrit.
    bad = {**form, "amount_1": "5", "origin": "Erreur"}
    r = client.post("/operations/enregistrer", data=bad)
    assert r.status_code == 200 and "ventilations" in r.text

    r = client.post(f"/operations/{saved['id']}/supprimer", follow_redirects=False)
    assert r.status_code == 303
    assert client.get(f"{API}/operations/{saved['id']}", headers=seeded["auth"]).json()["meta"][
        "deleted_at"
    ]


def test_transfer_topup_from_form(client: TestClient, seeded: dict[str, Any]) -> None:
    form = {
        "nature": "transfer_in",
        "date": date.today().isoformat(),
        "amount": "100",
        "role": "topup",
        "topup_line": seeded["lines"]["food"],
        "topup_period": "month",
    }
    assert (
        client.post("/operations/enregistrer", data=form, follow_redirects=False).status_code == 303
    )
    status = client.get(f"{API}/budget/status", headers=seeded["auth"]).json()["limits"]
    assert status[0]["topup"] == 10000


def test_limits_goals_bills_settings(client: TestClient, seeded: dict[str, Any]) -> None:
    auth = seeded["auth"]
    r = client.post(
        "/limites",
        data={"line_id": "global", "period": "month", "amount": "2 000"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert any(
        x["data"]["budget_line_id"] is None
        for x in client.get(f"{API}/budget-limits", headers=auth).json()
    )

    client.post(
        "/objectifs", data={"name": "Sofa", "target": "1200", "saved": "500", "icon": "ph-armchair"}
    )
    sofa = next(
        g for g in client.get(f"{API}/goals", headers=auth).json() if g["data"]["name"] == "Sofa"
    )
    client.post(f"/objectifs/{sofa['id']}/versement", data={"amount": "100", "sign": "out"})
    progress = next(
        p
        for p in client.get(f"{API}/goals/progress", headers=auth).json()
        if p["goal_id"] == sofa["id"]
    )
    assert progress["saved"] == 40000

    client.post(f"/factures/{seeded['bill']}/payee")
    paid = [
        o
        for o in client.get(f"{API}/operations", headers=auth).json()
        if o["data"]["recurring_id"] == seeded["bill"]
    ]
    assert len(paid) == 1 and "Payée" in client.get("/factures").text

    r = client.post(
        "/parametres/foyer",
        data={
            "name": "Maison",
            "currency": "EUR",
            "locale": "en",
            "alert_threshold_pct": "80",
            "match_tolerance_days": "3",
            "goal_warning_days": "14",
            "split_mode": "custom",
            f"split_{seeded['a']}": "55",
            f"split_{seeded['b']}": "45",
            "public_url": "http://192.168.1.19:8100",
            "joint_account_mode": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    household = client.get(f"{API}/household", headers=auth).json()["data"]
    assert (
        household["default_split"] == {seeded["a"]: 55, seeded["b"]: 45}
        and household["locale"] == "en"
        and household["joint_account_mode"] is True
    )
    assert 'lang="en"' in client.get("/").text and "Left to spend" in client.get("/").text

    client.post(
        "/parametres/personnes", data={"id": seeded["b"], "name": "Samuel"}
    )  # case « active » décochée
    sam = client.get(f"{API}/persons/{seeded['b']}", headers=auth).json()["data"]
    assert sam == {**sam, "name": "Samuel", "active": False}


def test_line_management(client: TestClient, seeded: dict[str, Any]) -> None:
    ids = seeded["lines"]
    client.post(
        "/parametres/lignes",
        data={"name": "Vacances", "kind": "expense", "icon": "ph-airplane-tilt"},
    )
    r = client.post(
        f"/parametres/lignes/{ids['groceries']}/supprimer",
        data={"reassign_to": ""},
        follow_redirects=False,
    )
    assert "err=" in r.headers["location"]  # utilisée : refus
    r = client.post(
        f"/parametres/lignes/{ids['groceries']}/supprimer",
        data={"reassign_to": ids["restaurants"]},
        follow_redirects=False,
    )
    assert "ok=deleted" in r.headers["location"]
    names = [
        x["data"]["name"] for x in client.get(f"{API}/budget-lines", headers=seeded["auth"]).json()
    ]
    assert "Vacances" in names and "Courses" not in names


def test_backup_from_dashboard(client: TestClient, settings: Settings) -> None:
    assert client.post("/parametres/sauvegardes", follow_redirects=False).status_code == 303
    name = next(settings.backups_dir.glob("escarcelle-*.tar.gz")).name
    assert client.get(f"/parametres/sauvegardes/{name}").status_code == 200
    assert client.get("/parametres/sauvegardes/..%2Fescarcelle.db").status_code == 404
    assert client.get("/export.csv").headers["content-type"].startswith("text/csv")


@pytest.fixture
def pin_client(tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(data_dir=tmp_path / "data", backup_enabled=False, dashboard_pin="4321")
    with TestClient(create_app(settings, background=False)) as c:
        yield c


def test_dashboard_pin(pin_client: TestClient) -> None:
    r = pin_client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/pin")
    assert (
        pin_client.post("/appairage", follow_redirects=False).status_code == 303
    )  # pas d'appairage sans PIN
    assert "Code incorrect" in pin_client.post("/pin", data={"pin": "0000"}).text
    r = pin_client.post("/pin", data={"pin": "4321"}, follow_redirects=False)
    assert r.status_code == 303 and "escarcelle_pin" in r.cookies
    assert pin_client.get("/").status_code == 200
    assert pin_client.get("/health").status_code == 200  # l'API n'est pas concernée par le PIN


def test_pairing_qr_scales_with_css(client: TestClient) -> None:
    """Le QR doit porter un viewBox et pas de taille fixe : le CSS le met à 220 px sans le rogner."""
    page = client.post("/appairage").text
    start = page.index("<svg", page.index('class="qr"'))
    svg = page[start : page.index(">", start)]
    assert "viewBox=" in svg
    assert "width=" not in svg and "height=" not in svg


def test_budgets_lists_every_sub_line(client: TestClient, seeded: dict[str, Any]) -> None:
    """Une sous-ligne sans limite ni dépense restait invisible : impossible d'y poser une limite."""
    page = client.get("/budgets").text
    for key in ("vet", "pet_food"):
        assert f"/budgets/ligne/{seeded['lines'][key]}" in page, key


# ── Solde des comptes par recalage ───────────────────────────────────────────────────────
def account(client: TestClient, auth: dict[str, str], name: str, **extra: Any) -> str:
    r = client.post(f"{API}/accounts", json={"name": name, **extra}, headers=auth)
    assert r.status_code in (200, 201), r.text
    account_id: str = r.json()["id"]
    return account_id


def spend(client: TestClient, s: dict[str, Any], account_id: str, amount: int, day: date) -> None:
    r = client.post(
        f"{API}/operations",
        json={
            "date": day.isoformat(),
            "direction": "out",
            "kind": "expense",
            "amount": amount,
            "account_id": account_id,
            "paid_by": s["a"],
            "allocations": [{"budget_line_id": s["lines"]["groceries"], "amount": amount}],
        },
        headers=s["auth"],
    )
    assert r.status_code in (200, 201), r.text


def accounts_card(html: str) -> str:
    start = html.index('id="accounts-card"')
    return html[start : html.index("</section>", start)]


def test_home_accounts_card(client: TestClient, seeded: dict[str, Any]) -> None:
    auth = seeded["auth"]
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    joint = account(client, auth, "Compte joint", balance_date=yesterday, balance_amount=100000)
    perso = account(client, auth, "Compte perso")
    spend(client, seeded, joint, 4250, date.today())
    spend(client, seeded, perso, 999, date.today())
    card = accounts_card(client.get("/").text)
    assert "Compte joint" in card
    assert "957,50" in card
    assert "Compte perso" not in card


def test_home_hides_archived_or_deleted_accounts(
    client: TestClient, seeded: dict[str, Any]
) -> None:
    auth = seeded["auth"]
    today = date.today().isoformat()
    archived = account(
        client, auth, "Ancien compte", archived=True, balance_date=today, balance_amount=100
    )
    deleted = account(client, auth, "Compte fermé", balance_date=today, balance_amount=100)
    assert client.delete(f"{API}/accounts/{deleted}", headers=auth).status_code in (200, 204)
    assert archived
    card = accounts_card(client.get("/").text)
    assert "Ancien compte" not in card
    assert "Compte fermé" not in card
    assert "Indiquer le solde de vos comptes" in card


def test_home_balance_line_only_when_owed(client: TestClient, seeded: dict[str, Any]) -> None:
    html = client.get("/").text
    assert '/solder"' in html
    form = re.search(
        r'name="from_person" value="([^"]+)".*?name="to_person" value="([^"]+)".*?'
        r'name="amount" value="(\d+)"',
        html,
        re.S,
    )
    assert form
    client.post(
        "/solder",
        data={"from_person": form[1], "to_person": form[2], "amount": form[3]},
    )
    html = client.get("/").text
    assert '/solder"' not in html
    assert "Vous êtes quittes" not in html


def account_data(client: TestClient, auth: dict[str, str], account_id: str) -> dict[str, Any]:
    data: dict[str, Any] = client.get(f"{API}/accounts/{account_id}", headers=auth).json()["data"]
    return data


def test_account_balance_preview_and_save(client: TestClient, seeded: dict[str, Any]) -> None:
    auth = seeded["auth"]
    today = date.today()
    acc = account(
        client,
        auth,
        "Compte joint",
        balance_date=(today - timedelta(days=3)).isoformat(),
        balance_amount=100000,
    )
    spend(client, seeded, acc, 1240, today - timedelta(days=1))
    url = f"/parametres/comptes/{acc}/solde"
    assert client.get(url).status_code == 200
    page = client.post(
        url, data={"action": "preview", "date": today.isoformat(), "amount": "1 000,00"}
    ).text
    assert "987,60" in page
    assert "+12,40" in page
    r = client.post(
        url,
        data={"action": "save", "date": today.isoformat(), "amount": "1 000,00"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    data = account_data(client, auth, acc)
    assert data["balance_date"] == today.isoformat()
    assert data["balance_amount"] == 100000
    assert data["name"] == "Compte joint"
    settings_page = client.get("/parametres").text
    assert f"/parametres/comptes/{acc}/solde" in settings_page
    assert "1\u202f000,00" in settings_page or "1 000,00" in settings_page


def test_account_balance_rejects_bad_input(client: TestClient, seeded: dict[str, Any]) -> None:
    auth = seeded["auth"]
    acc = account(client, auth, "Compte joint")
    url = f"/parametres/comptes/{acc}/solde"
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    page = client.post(url, data={"action": "save", "date": tomorrow, "amount": "10"})
    assert page.status_code == 200
    assert "toast-error" in page.text
    page = client.post(
        url, data={"action": "save", "date": date.today().isoformat(), "amount": "abc"}
    )
    assert "toast-error" in page.text
    data = account_data(client, auth, acc)
    assert data["balance_date"] is None
    assert data["balance_amount"] is None


def test_account_balance_preview_before_calibration(
    client: TestClient, seeded: dict[str, Any]
) -> None:
    auth = seeded["auth"]
    today = date.today()
    acc = account(
        client,
        auth,
        "Compte joint",
        balance_date=(today - timedelta(days=1)).isoformat(),
        balance_amount=100000,
    )
    url = f"/parametres/comptes/{acc}/solde"
    earlier = (today - timedelta(days=5)).isoformat()
    page = client.post(url, data={"action": "preview", "date": earlier, "amount": "500"}).text
    assert "Escarcelle calculait" not in page
    client.post(url, data={"action": "save", "date": earlier, "amount": "500"})
    data = account_data(client, auth, acc)
    assert data["balance_date"] == earlier
    assert data["balance_amount"] == 50000


def test_account_balance_clear(client: TestClient, seeded: dict[str, Any]) -> None:
    auth = seeded["auth"]
    acc = account(
        client, auth, "Compte joint", balance_date=date.today().isoformat(), balance_amount=1
    )
    client.post(f"/parametres/comptes/{acc}/solde", data={"action": "clear"})
    data = account_data(client, auth, acc)
    assert data["balance_date"] is None
    assert data["balance_amount"] is None


def test_account_form_keeps_calibration(client: TestClient, seeded: dict[str, Any]) -> None:
    auth = seeded["auth"]
    today = date.today().isoformat()
    acc = account(client, auth, "Compte joint", balance_date=today, balance_amount=4200)
    client.post("/parametres/comptes", data={"id": acc, "name": "Compte commun"})
    data = account_data(client, auth, acc)
    assert data["name"] == "Compte commun"
    assert data["balance_date"] == today
    assert data["balance_amount"] == 4200


# ── « Appliquer aux autres périodes » et total des budgets ───────────────────────────────
def limits_of(client: TestClient, auth: dict[str, str], line_id: str) -> list[dict[str, Any]]:
    return [
        x["data"]
        for x in client.get(f"{API}/budget-limits", headers=auth).json()
        if x["data"]["budget_line_id"] == line_id
    ]


def test_limit_spread_to_other_periods(client: TestClient, seeded: dict[str, Any]) -> None:
    auth, food, a = seeded["auth"], seeded["lines"]["food"], seeded["a"]
    client.post(
        "/limites",
        data={"line_id": food, "period": "month", "amount": "100", "person": a},
    )
    monthly = next(
        x
        for x in client.get(f"{API}/budget-limits", headers=auth).json()
        if x["data"]["budget_line_id"] == food and x["data"]["person_id"] is None
    )
    client.post(
        "/limites",
        data={
            "id": monthly["id"],
            "line_id": food,
            "period": "month",
            "amount": "500",
            "spread": "1",
        },
    )
    household = {
        x["period"]: x["amount"] for x in limits_of(client, auth, food) if x["person_id"] is None
    }
    assert household == {"month": 50000, "quarter": 150000, "year": 600000}
    # La limite d'une personne n'est pas touchée.
    mine = [
        (x["period"], x["amount"]) for x in limits_of(client, auth, food) if x["person_id"] == a
    ]
    assert mine == [("month", 10000)]
    # Repartir de l'année remplace les montants existants, sans doublon.
    yearly = next(
        x
        for x in client.get(f"{API}/budget-limits", headers=auth).json()
        if x["data"]["budget_line_id"] == food and x["data"]["period"] == "year"
    )
    client.post(
        "/limites",
        data={
            "id": yearly["id"],
            "line_id": food,
            "period": "year",
            "amount": "1 000",
            "spread": "1",
        },
    )
    rows = [x for x in limits_of(client, auth, food) if x["person_id"] is None]
    assert sorted((x["period"], x["amount"]) for x in rows) == [
        ("month", 8333),
        ("quarter", 25000),
        ("year", 100000),
    ]


def test_limit_spread_ignores_custom(client: TestClient, seeded: dict[str, Any]) -> None:
    auth, energy = seeded["auth"], seeded["lines"]["energy"]
    client.post(
        "/limites",
        data={
            "line_id": energy,
            "period": "custom",
            "amount": "300",
            "spread": "1",
            "starts_on": "2026-07-01",
            "ends_on": "2026-07-31",
        },
    )
    assert [x["period"] for x in limits_of(client, auth, energy)] == ["custom"]


def test_budgets_total_row(client: TestClient, seeded: dict[str, Any]) -> None:
    auth, ids = seeded["auth"], seeded["lines"]
    # Énergie (ligne parente) : 100 € ; restaurants (sous-ligne d'alimentation, qui a déjà
    # sa limite) : 50 €, non ajoutés au total pour ne pas compter l'alimentation deux fois.
    for line, cents in (("energy", 10000), ("restaurants", 5000)):
        client.post(
            f"{API}/budget-limits",
            json={"budget_line_id": ids[line], "period": "month", "amount": cents},
            headers=auth,
        )
    html = client.get("/budgets").text
    foot = html[html.index("<tfoot>") : html.index("</tfoot>")]
    # Consommé : 42,50 + 19,90 (courses, sous-ligne d'alimentation, comptées une fois).
    assert "62" in foot
    # Limites : alimentation 500 + énergie 100.
    assert "600" in foot
    assert "650" not in foot
