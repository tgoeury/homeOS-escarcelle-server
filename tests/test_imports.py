"""Relevés (phase 7) : analyse, dédoublonnage, rapprochement, revue, apprentissage."""

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import Phone

API = "/api/v1"
FIXTURES = Path(__file__).parent / "fixtures"


def upload(
    client: TestClient,
    auth: dict[str, str],
    name: str,
    account: str | None,
    content: bytes | None = None,
) -> Any:
    data = content if content is not None else (FIXTURES / name).read_bytes()
    params = {"account_id": account} if account else {}
    r = client.post(f"{API}/imports", files={"file": (name, data)}, params=params, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def household(client: TestClient, phone: Phone) -> dict[str, Any]:
    auth = phone.headers
    lines = {
        x["data"]["seed_key"]: x["id"]
        for x in client.get(f"{API}/budget-lines", headers=auth).json()
    }
    alex = client.post(f"{API}/persons", json={"name": "Alex"}, headers=auth).json()["id"]
    joint = client.post(f"{API}/accounts", json={"name": "Joint"}, headers=auth).json()["id"]
    perso = client.post(
        f"{API}/accounts", json={"name": "Perso Alex", "owner_id": alex}, headers=auth
    ).json()["id"]
    ops = {}
    for origin, day, amount, line in (
        ("Carrefour", "2026-11-23", 8412, "groceries"),
        ("Pizzeria", "2026-11-21", 4250, "restaurants"),
    ):
        ops[origin] = client.post(
            f"{API}/operations",
            json={
                "date": day,
                "direction": "out",
                "kind": "expense",
                "amount": amount,
                "origin": origin,
                "allocations": [{"budget_line_id": lines[line], "amount": amount}],
            },
            headers=auth,
        ).json()["id"]
    client.post(
        f"{API}/merchant-rules",
        json={"pattern": "edf", "budget_line_id": lines["energy"]},
        headers=auth,
    )
    return {"auth": auth, "lines": lines, "joint": joint, "perso": perso, "ops": ops, "alex": alex}


def by_label(imp: dict[str, Any], text: str) -> dict[str, Any]:
    return next(line for line in imp["lines"] if text in line["label"])


def test_csv_reconciliation(client: TestClient, household: dict[str, Any]) -> None:
    imp = upload(client, household["auth"], "releve_joint.csv", household["joint"])
    assert imp["format"] == "csv" and imp["line_count"] == 6 and imp["period_start"] == "2026-11-18"
    carrefour = by_label(imp, "CARREFOUR")
    assert (
        carrefour["status"] == "matched"
        and carrefour["operation_id"] == household["ops"]["Carrefour"]
    )
    pizza = by_label(imp, "PIZZERIA")  # saisie la veille du débit : rapprochée quand même
    assert pizza["status"] == "matched" and pizza["operation_id"] == household["ops"]["Pizzeria"]
    edf = by_label(imp, "EDF")
    assert edf["status"] == "new" and edf["suggested_line_id"] == household["lines"]["energy"]
    salary = by_label(imp, "SALAIRE")
    assert salary["amount"] == 250000 and salary["status"] == "new"
    assert [x["label"] for x in imp["lines"]].count(
        "CB BOULANGERIE DUPONT 18/11"
    ) == 2  # deux achats identiques


def test_reimport_creates_nothing(client: TestClient, household: dict[str, Any]) -> None:
    first = upload(client, household["auth"], "releve_joint.csv", household["joint"])
    again = upload(client, household["auth"], "releve_joint.csv", household["joint"])
    assert again["duplicate"] is True and again["id"] == first["id"]
    # Relevé suivant qui recouvre le précédent : seules les nouvelles lignes sont gardées.
    extended = (
        FIXTURES / "releve_joint.csv"
    ).read_bytes() + "24/11/2026;CB CINEMA;12,00;;\r\n".encode("cp1252")
    nxt = upload(client, household["auth"], "releve_suivant.csv", household["joint"], extended)
    assert nxt["line_count"] == 1 and nxt["duplicate_count"] == 6


def test_personal_account_defaults_to_personal(
    client: TestClient, household: dict[str, Any]
) -> None:
    imp = upload(client, household["auth"], "releve.qif", household["perso"])
    assert {x["status"] for x in imp["lines"]} == {"personal"}


def test_ofx_and_pdf(client: TestClient, household: dict[str, Any]) -> None:
    ofx = upload(client, household["auth"], "releve.ofx", household["joint"])
    assert by_label(ofx, "CARREFOUR")["status"] == "matched"
    assert by_label(ofx, "MUTUELLE")["amount"] == 1300
    pdf = upload(client, household["auth"], "releve_generique.pdf", household["joint"])
    assert pdf["format"] == "pdf" and pdf["line_count"] == 4
    assert by_label(pdf, "TOTALENERGIES")["amount"] == -106120


def test_review_actions_and_learning(client: TestClient, household: dict[str, Any]) -> None:
    auth, lines = household["auth"], household["lines"]
    imp = upload(client, auth, "releve_joint.csv", household["joint"])
    url = f"{API}/imports/{imp['id']}/lines"
    boulangerie = [x for x in imp["lines"] if "BOULANGERIE" in x["label"]]

    r = client.post(
        f"{url}/{boulangerie[0]['id']}/resolve",
        json={"action": "create", "budget_line_id": lines["groceries"]},
        headers=auth,
    )
    assert r.json()["status"] == "created"
    op = client.get(f"{API}/operations/{r.json()['operation_id']}", headers=auth).json()["data"]
    assert (
        op["source"] == "import"
        and op["account_id"] == household["joint"]
        and op["amount"] == 120
        and op["shared"] is True
    )
    rules = {
        x["data"]["pattern"]: x["data"]
        for x in client.get(f"{API}/merchant-rules", headers=auth).json()
    }
    assert rules["boulangerie dupont"]["budget_line_id"] == lines["groceries"]  # appris

    salary = by_label(imp, "SALAIRE")
    r = client.post(
        f"{url}/{salary['id']}/resolve",
        json={"action": "create", "budget_line_id": lines["salaries"]},
        headers=auth,
    )
    assert (
        client.get(f"{API}/operations/{r.json()['operation_id']}", headers=auth).json()["data"][
            "kind"
        ]
        == "income"
    )

    client.post(f"{url}/{boulangerie[1]['id']}/resolve", json={"action": "ignored"}, headers=auth)
    bad = client.post(
        f"{url}/{by_label(imp, 'EDF')['id']}/resolve",
        json={"action": "confirm", "operation_id": household["ops"]["Carrefour"]},
        headers=auth,
    )
    assert bad.status_code == 422  # déjà rapprochée d'une autre ligne

    result = client.post(f"{API}/imports/{imp['id']}/create-all", headers=auth).json()
    assert result["created"] == 1  # EDF, grâce à la règle « edf » → Énergie
    assert result["to_review"] == 0
    listing = client.get(f"{API}/imports", headers=auth).json()
    assert listing[0]["counts"] == {"matched": 2, "created": 3, "ignored": 1}


def test_unreadable_file(client: TestClient, household: dict[str, Any]) -> None:
    r = client.post(
        f"{API}/imports",
        files={"file": ("x.csv", b"rien;de;lisible\n1;2;3\n")},
        headers=household["auth"],
    )
    assert r.status_code == 422 and "en-tête" in r.text


def test_dashboard_review(client: TestClient, household: dict[str, Any]) -> None:
    r = client.post(
        "/releves",
        files={"file": ("releve_joint.csv", (FIXTURES / "releve_joint.csv").read_bytes())},
        data={"account": household["joint"]},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "ok=imported" in r.headers["location"]
    page = client.get(r.headers["location"])
    assert page.status_code == 200 and "Rapprochée" in page.text and "PRLV SEPA EDF" in page.text
    assert "Relevés" in client.get("/").text  # l'entrée apparaît dans le menu
    import_id = r.headers["location"].split("/releves/")[1].split("?")[0]
    imp = client.get(f"{API}/imports/{import_id}", headers=household["auth"]).json()
    edf = by_label(imp, "EDF")
    r = client.post(
        f"/releves/{import_id}/lignes/{edf['id']}",
        data={
            "action": "create",
            "line": household["lines"]["energy"],
            "shared_present": "1",
            "shared": "on",
        },
        follow_redirects=False,
    )
    assert "ok=saved" in r.headers["location"]
    assert client.get("/releves").status_code == 200


def test_statement_replaces_auto_recorded_due(
    client: TestClient, household: dict[str, Any]
) -> None:
    """La ligne du relevé (montant réel) remplace l'échéance enregistrée d'office (ADR-048) ;
    un paiement saisi à la main, lui, n'est pas doublé (ADR-050)."""
    from datetime import date

    from escarcelle.db.base import uuid7
    from escarcelle.db.models import Operation, StatementImport, StatementLine
    from escarcelle.entities import DuplicatePayment
    from escarcelle.imports.service import create_operation
    from escarcelle.jobs.autopay import autopay
    from tests.conftest import database

    auth, lines = household["auth"], household["lines"]
    energy = lines["energy"]
    bill = client.post(
        f"{API}/recurring",
        json={
            "name": "EDF",
            "amount": 8000,
            "estimated": True,
            "anchor_date": "2026-01-10",
            "budget_line_id": lines["energy"],
        },
        headers=auth,
    ).json()["id"]

    def statement_line(session: Any, amount: int) -> StatementLine:
        imp = StatementImport(id=uuid7(), filename="r.csv", format="csv", sha256=uuid7())
        line = StatementLine(
            id=uuid7(),
            import_id=imp.id,
            position=0,
            day=date(2026, 12, 11),
            label="PRLV EDF",
            normalized="edf",
            amount=amount,
            fingerprint=uuid7(),
            status="new",
            recurring_id=bill,
        )
        session.add_all([imp, line])
        session.flush()
        return line

    with database(client).session() as session:
        (auto,) = autopay(session, date(2026, 12, 10))
        op = create_operation(session, statement_line(session, -8734), energy, None, "dash", None)
        assert op.amount == 8734
        assert session.get(Operation, auto.id).deleted_at is not None  # remplacée

        # Le paiement retenu n'est plus celui du serveur : une seconde ligne est refusée.
        with pytest.raises(DuplicatePayment):
            create_operation(session, statement_line(session, -8734), energy, None, "dash", None)
