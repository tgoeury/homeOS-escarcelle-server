"""API REST : santé, authentification, appairage, CRUD, validations, calculs, exports."""

from datetime import date
from typing import Any

from fastapi.testclient import TestClient

from escarcelle import API_VERSION
from escarcelle.db.base import uuid7
from escarcelle.services.pairing import create_code
from tests.conftest import Phone, database, pair

API = "/api/v1"


def post(client: TestClient, auth: dict[str, str], path: str, data: dict[str, Any]) -> Any:
    response = client.post(f"{API}{path}", json=data, headers=auth)
    assert response.status_code == 201, response.text
    return response.json()


def lines_by_key(client: TestClient, auth: dict[str, str]) -> dict[str, str]:
    lines = client.get(f"{API}/budget-lines", headers=auth).json()
    return {x["data"]["seed_key"]: x["id"] for x in lines}


# ── santé et démarrage ───────────────────────────────────────────────────────────────────
def test_health_is_public(client: TestClient) -> None:
    for path in ("/health", f"{API}/health"):
        body = client.get(path).json()
        assert body["status"] == "ok"
        assert body["api_version"] == API_VERSION
        assert body["public_url"] == "http://testserver"


def test_public_url_from_household(client: TestClient, auth: dict[str, str]) -> None:
    household = client.get(f"{API}/household", headers=auth).json()["data"]
    household["public_url"] = "http://192.168.1.19:8100"
    assert client.put(f"{API}/household", json=household, headers=auth).status_code == 200
    assert client.get("/health").json()["public_url"] == "http://192.168.1.19:8100"


def test_default_lines_seeded(client: TestClient, auth: dict[str, str]) -> None:
    lines = client.get(f"{API}/budget-lines", headers=auth).json()
    by_key = {x["data"]["seed_key"]: x["data"] for x in lines}
    assert len(lines) == 20
    assert by_key["pets"]["name"] == "Animaux"
    pets = next(x["id"] for x in lines if x["data"]["seed_key"] == "pets")
    assert by_key["vet"]["parent_id"] == pets and by_key["pet_food"]["parent_id"] == pets
    assert by_key["salaries"]["kind"] == "income"


def test_api_requires_token(client: TestClient) -> None:
    assert client.get(f"{API}/persons").status_code == 401
    bad = {"Authorization": "Bearer nimporte-quoi"}
    assert client.get(f"{API}/persons", headers=bad).status_code == 401


# ── appairage ────────────────────────────────────────────────────────────────────────────
def test_pairing_code_single_use(client: TestClient) -> None:
    with database(client).session() as session:
        code = create_code(session).code
    first = client.post(f"{API}/pairing/claim", json={"code": code, "device_name": "A"})
    assert first.status_code == 200
    assert first.json()["household"]["data"]["currency"] == "EUR"
    again = client.post(f"{API}/pairing/claim", json={"code": code, "device_name": "B"})
    assert again.status_code == 403


def test_pairing_locks_after_five_failures(client: TestClient) -> None:
    with database(client).session() as session:
        code = create_code(session).code
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        r = client.post(f"{API}/pairing/claim", json={"code": wrong})
        assert r.status_code == 403
    # Le bon code est désormais bloqué : il faut en générer un nouveau.
    assert client.post(f"{API}/pairing/claim", json={"code": code}).status_code == 403


def test_new_code_cancels_previous(client: TestClient) -> None:
    with database(client).session() as session:
        old = create_code(session).code
        create_code(session)
    assert client.post(f"{API}/pairing/claim", json={"code": old}).status_code == 403


def test_revoked_device_is_rejected(client: TestClient) -> None:
    claim = pair(client)
    headers = {"Authorization": f"Bearer {claim['token']}"}
    assert client.get(f"{API}/persons", headers=headers).status_code == 200
    r = client.post(f"/appareils/{claim['device_id']}/revoquer", follow_redirects=False)
    assert r.status_code == 303
    assert client.get(f"{API}/persons", headers=headers).status_code == 401


def test_device_person(client: TestClient, phone: Phone) -> None:
    person = post(client, phone.headers, "/persons", {"name": "Alex"})
    r = client.put(f"{API}/devices/me", json={"person_id": person["id"]}, headers=phone.headers)
    assert r.json()["person_id"] == person["id"]


# ── CRUD et validations ──────────────────────────────────────────────────────────────────
def test_crud_roundtrip(client: TestClient, auth: dict[str, str]) -> None:
    created = post(client, auth, "/persons", {"name": "  Alex  ", "color": "#9184d9"})
    assert created["data"]["name"] == "Alex"
    pid = created["id"]
    updated = client.put(f"{API}/persons/{pid}", json={"name": "Alexandra"}, headers=auth)
    assert updated.json()["data"]["name"] == "Alexandra"
    assert updated.json()["meta"]["revision"] > created["meta"]["revision"]
    assert client.delete(f"{API}/persons/{pid}", headers=auth).status_code == 204
    assert client.get(f"{API}/persons", headers=auth).json() == []
    deleted = client.get(f"{API}/persons", params={"include_deleted": True}, headers=auth).json()
    assert deleted[0]["meta"]["deleted_at"] is not None


def test_put_with_client_id(client: TestClient, auth: dict[str, str]) -> None:
    oid = uuid7()
    r = client.put(f"{API}/accounts/{oid}", json={"name": "Compte joint"}, headers=auth)
    assert r.status_code == 200 and r.json()["id"] == oid


def expense(line: str, amount: int, **extra: Any) -> dict[str, Any]:
    return {
        "date": "2026-11-10",
        "direction": "out",
        "kind": "expense",
        "amount": amount,
        "allocations": [{"budget_line_id": line, "amount": amount}],
        **extra,
    }


def test_operation_validation(client: TestClient, auth: dict[str, str]) -> None:
    lines = lines_by_key(client, auth)
    cases = [
        {**expense(lines["groceries"], 1000), "direction": "in"},  # sens incohérent
        {**expense(lines["groceries"], 1000), "amount": 999},  # ventilation ≠ montant
        {**expense(lines["groceries"], 1000), "allocations": []},  # sans ligne
        {**expense(lines["groceries"], 1000), "amount": 0},
        {  # virement entrant en rallonge sans période
            "date": "2026-11-10",
            "direction": "in",
            "kind": "transfer",
            "amount": 1000,
            "transfer_role": "topup",
        },
        {  # virement sortant ne peut pas être un revenu
            "date": "2026-11-10",
            "direction": "out",
            "kind": "transfer",
            "amount": 1000,
            "transfer_role": "income",
        },
    ]
    for case in cases:
        r = client.post(f"{API}/operations", json=case, headers=auth)
        assert r.status_code == 422, case
    # remboursement sur une ligne de revenus : refusé par la vérification en base
    refund = {**expense(lines["salaries"], 500), "direction": "in", "kind": "refund"}
    r = client.post(f"{API}/operations", json=refund, headers=auth)
    assert r.status_code == 422 and "dépenses" in r.text


def test_sub_line_depth_is_one(client: TestClient, auth: dict[str, str]) -> None:
    lines = lines_by_key(client, auth)
    r = client.post(
        f"{API}/budget-lines", json={"name": "Bio", "parent_id": lines["groceries"]}, headers=auth
    )
    assert r.status_code == 422 and "un seul niveau" in r.text


# ── calculs ──────────────────────────────────────────────────────────────────────────────
def test_budget_scenario(client: TestClient, auth: dict[str, str]) -> None:
    """Dépenses partagées, remboursement, rallonge, personnelle exclue, objectif."""
    lines = lines_by_key(client, auth)
    a = post(client, auth, "/persons", {"name": "A"})["id"]
    b = post(client, auth, "/persons", {"name": "B"})["id"]
    post(
        client,
        auth,
        "/budget-limits",
        {"budget_line_id": lines["food"], "period": "month", "amount": 80000},
    )
    post(
        client,
        auth,
        "/budget-limits",
        {"budget_line_id": lines["food"], "period": "week", "amount": 20000},
    )
    post(
        client, auth, "/operations", expense(lines["groceries"], 8000, paid_by=a, date="2026-11-02")
    )
    post(
        client,
        auth,
        "/operations",
        expense(lines["restaurants"], 15000, paid_by=b, date="2026-11-05"),
    )
    post(client, auth, "/operations", expense(lines["groceries"], 9900, paid_by=b, shared=False))
    post(
        client,
        auth,
        "/operations",
        {
            **expense(lines["health"], 2000, paid_by=a),
            "direction": "in",
            "kind": "refund",
        },
    )
    post(
        client,
        auth,
        "/operations",
        {
            "date": "2026-11-18",
            "direction": "in",
            "kind": "transfer",
            "amount": 10000,
            "transfer_role": "topup",
            "topup_line_id": lines["food"],
            "topup_period": "month",
        },
    )
    goal = post(
        client, auth, "/goals", {"name": "Vacances", "target": 200000, "deadline": "2027-06-21"}
    )
    post(
        client,
        auth,
        "/goal-entries",
        {"goal_id": goal["id"], "date": "2026-11-01", "amount": 50000},
    )
    post(
        client,
        auth,
        "/operations",
        {
            "date": "2026-11-20",
            "direction": "out",
            "kind": "transfer",
            "amount": 25000,
            "transfer_role": "goal",
            "goal_id": goal["id"],
        },
    )

    status = client.get(f"{API}/budget/status", params={"date": "2026-11-05"}, headers=auth).json()
    by_period = {x["period"]: x for x in status["limits"]}
    assert by_period["week"]["consumed"] == 23000 and by_period["week"]["state"] == "exceeded"
    assert by_period["month"]["consumed"] == 23000  # personnelle exclue
    assert by_period["month"]["topup"] == 10000 and by_period["month"]["amount"] == 90000

    consumption = client.get(
        f"{API}/budget/consumption", params={"from": "2026-11-01", "to": "2026-12-01"}, headers=auth
    ).json()
    assert consumption["total"] == 23000 - 2000  # remboursement santé déduit

    balance = client.get(f"{API}/balance", headers=auth).json()
    # A : +8000−4000 (courses) −7500 (resto) −2000+1000 (remboursement encaissé) = −4500
    assert balance["balances"] == {a: -4500, b: 4500}
    assert balance["suggestions"] == [{"from_person": a, "to_person": b, "amount": 4500}]

    progress = client.get(f"{API}/goals/progress", headers=auth).json()[0]
    assert progress["saved"] == 75000  # 500 € déjà épargnés + virement de 250 €

    insights = client.get(
        f"{API}/insights", params={"period": "month", "date": "2026-11-15"}, headers=auth
    ).json()
    assert insights["net_spent"] == 21000
    assert len(insights["history"]) == 6 and insights["history"][-1]["net_spent"] == 21000
    assert insights["by_person"] == {a: 4000 + 7500 - 1000, b: 4000 + 7500 - 1000}


def test_recurring_counts_as_planned(client: TestClient, auth: dict[str, str]) -> None:
    """Une facture rattachée à une ligne compte « à venir » jusqu'à son paiement (ADR-044)."""
    lines = lines_by_key(client, auth)
    a = post(client, auth, "/persons", {"name": "A"})["id"]
    post(client, auth, "/persons", {"name": "B"})
    post(client, auth, "/budget-limits", {"period": "month", "amount": 200000})
    post(
        client,
        auth,
        "/budget-limits",
        {"budget_line_id": lines["housing"], "period": "month", "amount": 100000},
    )
    first = date.today().replace(day=1)
    rent = post(
        client,
        auth,
        "/recurring",
        {
            "name": "Loyer",
            "amount": 90000,
            "anchor_date": first.isoformat(),
            "budget_line_id": lines["housing"],
            "paid_by": a,
        },
    )
    # Sans ligne de budget : jamais comptée dans les budgets.
    post(
        client,
        auth,
        "/recurring",
        {"name": "Divers", "amount": 1000, "anchor_date": first.isoformat()},
    )
    status = client.get(f"{API}/budget/status", headers=auth).json()["limits"]
    glob = next(x for x in status if x["budget_line_id"] is None)
    housing = next(x for x in status if x["budget_line_id"] == lines["housing"])
    assert (glob["consumed"], glob["planned"]) == (0, 90000)
    assert glob["remaining_after_planned"] == 110000 and glob["state"] == "ok"
    assert housing["planned"] == 90000

    # Payée (opération liée) : passe du « à venir » au réel.
    post(
        client,
        auth,
        "/operations",
        {
            **expense(lines["housing"], 90000, paid_by=a, date=first.isoformat()),
            "source": "recurring",
            "recurring_id": rent["id"],
        },
    )
    status = client.get(f"{API}/budget/status", headers=auth).json()["limits"]
    glob = next(x for x in status if x["budget_line_id"] is None)
    assert (glob["consumed"], glob["planned"]) == (90000, 0)


def test_autopay_records_reached_dues(client: TestClient, auth: dict[str, str]) -> None:
    """Une échéance atteinte et non payée est enregistrée par le serveur (ADR-048)."""
    from escarcelle.jobs.autopay import autopay

    lines = lines_by_key(client, auth)
    a = post(client, auth, "/persons", {"name": "A"})["id"]
    own = post(client, auth, "/accounts", {"name": "Perso A", "owner_id": a})["id"]

    def bill(name: str, anchor: date, **extra: Any) -> str:
        data = {"name": name, "amount": 90000, "anchor_date": anchor.isoformat(), **extra}
        return str(post(client, auth, "/recurring", data)["id"])

    rent = bill("Loyer", date(2026, 1, 5), budget_line_id=lines["housing"], account_id=own)
    later = bill("Assurance", date(2026, 1, 20), budget_line_id=lines["housing"])
    bill("Sans ligne", date(2026, 1, 1))  # pas de ligne : impossible à enregistrer
    paid = bill("Box", date(2026, 1, 2), budget_line_id=lines["housing"])
    post(
        client,
        auth,
        "/operations",
        {
            **expense(lines["housing"], 90000, paid_by=a, date="2026-12-01"),
            "source": "recurring",
            "recurring_id": paid,
        },
    )

    with database(client).session() as session:
        created = autopay(session, date(2026, 12, 7))
        assert [(o.recurring_id, o.day, o.paid_by) for o in created] == [
            (rent, date(2026, 12, 5), a)  # payeur : titulaire du compte de la facture
        ]
        assert created[0].source == "recurring" and created[0].allocations[0].amount == 90000
        created_id = created[0].id
    with database(client).session() as session:
        assert autopay(session, date(2026, 12, 7)) == []  # idempotent
        # Le 20, l'assurance tombe à son tour ; le loyer du mois est déjà réglé.
        assert [o.recurring_id for o in autopay(session, date(2026, 12, 20))] == [later]

    ops = client.get(f"{API}/operations", headers=auth).json()
    assert sum(1 for o in ops if o["data"]["recurring_id"] == rent) == 1

    # Seconde version du paiement (ADR-050) : refusée par l'API et par le dashboard.
    again = {
        **expense(lines["housing"], 90000, paid_by=a, date="2026-12-07"),
        "source": "recurring",
        "recurring_id": rent,
    }
    response = client.post(f"{API}/operations", json=again, headers=auth)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["operation_id"] == created_id
    response = client.post(f"/factures/{rent}/payee", follow_redirects=False)
    assert "err=" in response.headers["location"]
    ops = client.get(f"{API}/operations", headers=auth).json()
    assert sum(1 for o in ops if o["data"]["recurring_id"] == rent) == 1


def test_joint_account_mode(client: TestClient, auth: dict[str, str]) -> None:
    """Mode compte joint : les dépenses du compte joint sortent de l'équilibre (ADR-045)."""
    lines = lines_by_key(client, auth)
    a = post(client, auth, "/persons", {"name": "A"})["id"]
    b = post(client, auth, "/persons", {"name": "B"})["id"]
    joint = post(client, auth, "/accounts", {"name": "Joint"})["id"]
    own = post(client, auth, "/accounts", {"name": "Perso A", "owner_id": a})["id"]
    post(
        client,
        auth,
        "/operations",
        {**expense(lines["groceries"], 10000, paid_by=a), "account_id": joint},
    )
    post(
        client,
        auth,
        "/operations",
        {**expense(lines["groceries"], 6000, paid_by=a), "account_id": own},
    )
    assert client.get(f"{API}/balance", headers=auth).json()["balances"] == {a: 8000, b: -8000}

    household = client.get(f"{API}/household", headers=auth).json()["data"]
    response = client.put(
        f"{API}/household", json={**household, "joint_account_mode": True}, headers=auth
    )
    assert response.status_code == 200, response.text
    assert client.get(f"{API}/balance", headers=auth).json()["balances"] == {a: 3000, b: -3000}
    # Le budget du foyer compte toujours les deux dépenses.
    consumption = client.get(
        f"{API}/budget/consumption", params={"from": "2026-11-01", "to": "2026-12-01"}, headers=auth
    ).json()
    assert consumption["total"] == 16000


def test_delete_line_needs_reassign_or_archive(client: TestClient, auth: dict[str, str]) -> None:
    lines = lines_by_key(client, auth)
    op = post(
        client,
        auth,
        "/operations",
        {
            **expense(lines["groceries"], 3000),
            "amount": 5000,
            "allocations": [
                {"budget_line_id": lines["groceries"], "amount": 3000},
                {"budget_line_id": lines["restaurants"], "amount": 2000},
            ],
        },
    )
    post(
        client,
        auth,
        "/budget-limits",
        {"budget_line_id": lines["restaurants"], "period": "month", "amount": 1},
    )

    r = client.delete(f"{API}/budget-lines/{lines['food']}", headers=auth)
    assert r.status_code == 409 and r.json()["detail"]["children"] == 2
    r = client.delete(f"{API}/budget-lines/{lines['restaurants']}", headers=auth)
    assert r.status_code == 409 and r.json()["detail"]["operations"] == 1
    r = client.delete(
        f"{API}/budget-lines/{lines['restaurants']}",
        params={"reassign_to": lines["salaries"]},
        headers=auth,
    )
    assert r.status_code == 422  # pas le même type de ligne

    r = client.delete(
        f"{API}/budget-lines/{lines['restaurants']}",
        params={"reassign_to": lines["groceries"]},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    moved = client.get(f"{API}/operations/{op['id']}", headers=auth).json()
    assert moved["data"]["allocations"] == [{"budget_line_id": lines["groceries"], "amount": 5000}]
    assert moved["meta"]["revision"] > op["meta"]["revision"]  # se propagera aux téléphones
    limits = client.get(f"{API}/budget-limits", headers=auth).json()
    assert limits[0]["data"]["budget_line_id"] == lines["groceries"]

    r = client.delete(
        f"{API}/budget-lines/{lines['groceries']}", params={"archive": True}, headers=auth
    )
    assert r.json()["archived"] is True
    line = client.get(f"{API}/budget-lines/{lines['groceries']}", headers=auth).json()
    assert line["data"]["archived"] is True and line["meta"]["deleted_at"] is None


def test_exports(client: TestClient, auth: dict[str, str]) -> None:
    lines = lines_by_key(client, auth)
    post(client, auth, "/operations", expense(lines["groceries"], 2340, origin="Marché"))
    full = client.get(f"{API}/export.json", headers=auth).json()
    assert len(full["entities"]["operation"]) == 1
    csv = client.get(f"{API}/export.csv", params={"from": "2026-11-01"}, headers=auth)
    assert csv.headers["content-type"].startswith("text/csv")
    assert "-23,40;Courses;Marché" in csv.text


def test_today_default(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get(f"{API}/budget/status", headers=auth).json()
    assert r["date"] == date.today().isoformat() and r["limits"] == []
