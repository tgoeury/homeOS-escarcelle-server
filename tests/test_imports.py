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
    # Doublons proposés, jamais rapprochés d'office (ADR-052).
    carrefour = by_label(imp, "CARREFOUR")
    assert carrefour["status"] == "to_confirm" and carrefour["operation_id"] is None
    assert carrefour["candidates"][0] == household["ops"]["Carrefour"]
    details = carrefour["candidate_details"][0]
    assert details["origin"] == "Carrefour" and details["amount"] == 8412
    assert details["budget_line_id"] == household["lines"]["groceries"]
    pizza = by_label(imp, "PIZZERIA")  # saisie la veille du débit : proposée quand même
    assert pizza["status"] == "to_confirm"
    assert pizza["candidates"][0] == household["ops"]["Pizzeria"]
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
    assert by_label(ofx, "CARREFOUR")["candidates"][0] == household["ops"]["Carrefour"]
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
    for text in ("CARREFOUR", "PIZZERIA"):
        line = by_label(imp, text)
        r = client.post(
            f"{url}/{line['id']}/resolve",
            json={"action": "confirm", "operation_id": line["candidates"][0]},
            headers=auth,
        )
        assert r.json()["status"] == "matched"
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
    assert page.status_code == 200 and "PRLV SEPA EDF" in page.text
    assert "Doublon probable" in page.text and "Fusionner avec « Carrefour »" in page.text
    assert "Relevés" in client.get("/").text  # l'entrée apparaît dans le menu
    assert 'name="sel"' in page.text and "Enregistrer la sélection" in page.text
    assert "Créer les nouvelles" not in page.text  # remplacé par les cases à cocher
    import_id = r.headers["location"].split("/releves/")[1].split("?")[0]
    imp = client.get(f"{API}/imports/{import_id}", headers=household["auth"]).json()
    edf, carrefour = by_label(imp, "EDF"), by_label(imp, "CARREFOUR")
    salary, pizza = by_label(imp, "SALAIRE"), by_label(imp, "PIZZERIA")
    save = f"/releves/{import_id}/enregistrer"
    r = client.post(save, data={}, follow_redirects=False)
    assert "err=nothing_selected" in r.headers["location"]
    # Seules les lignes cochées sont enregistrées, chacune selon son action ; la ligne non
    # cochée (pizzeria) garde son action choisie sans effet.
    r = client.post(
        save,
        data={
            "sel": [edf["id"], carrefour["id"], salary["id"]],
            f"act_{edf['id']}": "create",
            f"line_{edf['id']}": household["lines"]["energy"],
            f"shared_{edf['id']}": "on",
            f"act_{carrefour['id']}": f"confirm:{household['ops']['Carrefour']}",
            f"line_{carrefour['id']}": "",
            f"act_{salary['id']}": "ignored",
            f"act_{pizza['id']}": "personal",
        },
        follow_redirects=False,
    )
    assert "ok=saved" in r.headers["location"], r.headers["location"]
    imp = client.get(f"{API}/imports/{import_id}", headers=household["auth"]).json()
    assert by_label(imp, "EDF")["status"] == "created"
    assert by_label(imp, "CARREFOUR")["operation_id"] == household["ops"]["Carrefour"]
    assert by_label(imp, "SALAIRE")["status"] == "ignored"
    assert by_label(imp, "PIZZERIA")["status"] == "to_confirm"
    # Renvoi du même formulaire (retour arrière) : rien n'est recréé, le refus est expliqué.
    r = client.post(
        save,
        data={
            "sel": [edf["id"]],
            f"act_{edf['id']}": "create",
            f"line_{edf['id']}": household["lines"]["energy"],
        },
        follow_redirects=False,
    )
    assert "err=" in r.headers["location"]
    assert "d%C3%A9j%C3%A0+enregistr%C3%A9e" in r.headers["location"]
    assert client.get(r.headers["location"]).status_code == 200
    # Ancienne route unitaire, toujours là pour « Annuler ».
    r = client.post(
        f"/releves/{import_id}/lignes/{salary['id']}",
        data={"action": "new"},
        follow_redirects=False,
    )
    assert "ok=saved" in r.headers["location"]
    assert client.get("/releves").status_code == 200


def test_batch_resolve_api(client: TestClient, household: dict[str, Any]) -> None:
    """Enregistrer la sélection (appli) : une ligne refusée n'empêche pas les autres."""
    auth, lines = household["auth"], household["lines"]
    imp = upload(client, auth, "releve_joint.csv", household["joint"])
    edf, carrefour = by_label(imp, "EDF"), by_label(imp, "CARREFOUR")
    boulangerie = [x for x in imp["lines"] if "BOULANGERIE" in x["label"]]
    r = client.post(
        f"{API}/imports/{imp['id']}/resolve",
        json={
            "lines": [
                {"line_id": edf["id"], "action": "create", "budget_line_id": lines["energy"]},
                {
                    "line_id": carrefour["id"],
                    "action": "confirm",
                    "operation_id": household["ops"]["Carrefour"],
                },
                # dépense sans ligne de budget : refusée seule
                {"line_id": boulangerie[0]["id"], "action": "create"},
                {"line_id": boulangerie[1]["id"], "action": "personal"},
            ]
        },
        headers=auth,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["saved"] == 3
    assert body["refused"] == [
        {"line_id": boulangerie[0]["id"], "message": "choisissez une ligne de dépenses"}
    ]
    status = {x["id"]: x["status"] for x in body["lines"]}
    assert status[edf["id"]] == "created" and status[carrefour["id"]] == "matched"
    assert status[boulangerie[0]["id"]] == "new" and status[boulangerie[1]["id"]] == "personal"
    ops = client.get(f"{API}/operations", headers=auth).json()
    assert sum(1 for op in ops if (op["data"].get("origin") or "").startswith("PRLV SEPA EDF")) == 1
    # Ligne d'un autre relevé, ou ligne déjà enregistrée : refusées, rien ne change.
    again = client.post(
        f"{API}/imports/{imp['id']}/resolve",
        json={
            "lines": [{"line_id": edf["id"], "action": "create", "budget_line_id": lines["energy"]}]
        },
        headers=auth,
    ).json()
    assert again["saved"] == 0 and again["refused"][0]["message"] == "ligne déjà enregistrée"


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


def test_purchase_day_in_card_labels() -> None:
    from datetime import date

    from escarcelle.imports.parsers import purchase_day

    debit = date(2026, 12, 8)
    assert purchase_day("ACHAT CB BORNERY        07.12.26", debit) == date(2026, 12, 7)
    assert purchase_day("CB PIZZERIA 04/12 4974XXXXXXXX1234", debit) == date(2026, 12, 4)
    assert purchase_day("CB LIBRAIRIE 30/12", date(2027, 1, 2)) == date(2026, 12, 30)
    # Pas une date d'achat : après le débit, trop ancienne, impossible, ou sans jour.
    for label in ("CB X 09.12.26", "CB X 18/11", "CB X 31.11.26", "ECHEANCE 12/2026", "PRLV EDF"):
        assert purchase_day(label, debit) is None, label


def test_bank_ofx_weekend_purchases(client: TestClient, household: dict[str, Any]) -> None:
    """Export OFX de la banque (une seule ligne, date d'achat dans le libellé) : un achat du
    vendredi saisi le jour même et débité le mardi est proposé comme doublon ; le confirmer
    fusionne, au montant du relevé (ADR-052)."""
    auth, lines, joint = household["auth"], household["lines"], household["joint"]

    def manual(origin: str, day: str, amount: int, line: str = "groceries") -> str:
        r = client.post(
            f"{API}/operations",
            json={
                "date": day,
                "direction": "out",
                "kind": "expense",
                "amount": amount,
                "origin": origin,
                "note": "saisie à la caisse",
                "account_id": None,
                "allocations": [{"budget_line_id": lines[line], "amount": amount}],
            },
            headers=auth,
        )
        assert r.status_code == 201, r.text
        return str(r.json()["id"])

    livre = manual("Livre", "2026-11-20", 2999, "leisure")  # vendredi, débité mardi : 4 jours
    pain = manual("Pain", "2026-11-22", 1240)
    peage = manual("Autoroute", "2026-11-27", 310, "transport")  # deux lignes à 3,10 €
    courses = manual("Supermarché", "2026-11-21", 5700)  # faute de frappe : 57,16 € débités

    imp = upload(client, auth, "releve_banque.ofx", joint)
    assert imp["format"] == "ofx" and imp["line_count"] == 10
    assert by_label(imp, "EMPLOYEUR")["amount"] == 150000
    assert by_label(imp, "LIBRAIRIE")["date"] == "2026-11-24"  # la ligne garde la date de débit
    assert by_label(imp, "LIBRAIRIE")["candidates"] == [livre]
    assert by_label(imp, "BOULANGERIE")["candidates"] == [pain]
    assert by_label(imp, "SUPERMARCHE")["candidates"] == [courses]  # montant proche
    # « Autoroute » va au péage (libellé proche), pas à l'aire listée avant lui.
    toll = next(x for x in imp["lines"] if "PEAGE AUTOROUT 27" in x["label"])
    assert toll["status"] == "to_confirm" and toll["candidates"] == [peage]
    assert by_label(imp, "AIRE DU LAC")["status"] == "new"
    assert all(x["status"] != "matched" for x in imp["lines"])  # rien d'office
    # Le péage du 28 n'a pas de saisie : ligne prédite d'après l'opération « Autoroute ».
    other = next(x for x in imp["lines"] if "PEAGE AUTOROUT 28" in x["label"])
    assert other["status"] == "new" and other["suggested_line_id"] == lines["transport"]

    # Fusion : le relevé donne montant et date d'achat, la saisie garde le reste.
    sup = by_label(imp, "SUPERMARCHE")
    r = client.post(
        f"{API}/imports/{imp['id']}/lines/{sup['id']}/resolve",
        json={"action": "confirm", "operation_id": courses},
        headers=auth,
    )
    assert r.json()["status"] == "matched" and r.json()["operation_id"] == courses
    env = client.get(f"{API}/operations/{courses}", headers=auth).json()
    op = env["data"]
    assert op["amount"] == 5716 and op["allocations"][0]["amount"] == 5716
    assert op["allocations"][0]["budget_line_id"] == lines["groceries"]
    assert op["origin"] == "Supermarché" and op["note"] == "saisie à la caisse"
    assert op["date"] == "2026-11-21" and op["account_id"] == joint and op["source"] == "manual"
    rules = {x["data"]["pattern"] for x in client.get(f"{API}/merchant-rules", headers=auth).json()}
    assert "supermarche" in rules

    # « Créer » en lot : seulement les nouvelles avec une ligne prédite, jamais un doublon.
    result = client.post(f"{API}/imports/{imp['id']}/create-all", headers=auth).json()
    assert result["created"] == 1
    created = next(x for x in result["lines"] if "PEAGE AUTOROUT 28" in x["label"])
    op = client.get(f"{API}/operations/{created['operation_id']}", headers=auth).json()["data"]
    assert op["date"] == "2026-11-28" and op["amount"] == 310  # date d'achat, pas de débit
    assert by_label(result, "LIBRAIRIE")["status"] == "to_confirm"


def test_merge_rescales_split(client: TestClient, household: dict[str, Any]) -> None:
    """Une opération ventilée sur deux lignes garde ses proportions à la fusion."""
    auth, lines, joint = household["auth"], household["lines"], household["joint"]
    op_id = client.post(
        f"{API}/operations",
        json={
            "date": "2026-11-21",
            "direction": "out",
            "kind": "expense",
            "amount": 5700,
            "origin": "Supermarché",
            "allocations": [
                {"budget_line_id": lines["groceries"], "amount": 3800},
                {"budget_line_id": lines["home_care"], "amount": 1900},
            ],
        },
        headers=auth,
    ).json()["id"]
    imp = upload(client, auth, "releve_banque.ofx", joint)
    sup = by_label(imp, "SUPERMARCHE")
    client.post(
        f"{API}/imports/{imp['id']}/lines/{sup['id']}/resolve",
        json={"action": "confirm", "operation_id": op_id},
        headers=auth,
    )
    op = client.get(f"{API}/operations/{op_id}", headers=auth).json()["data"]
    assert [a["amount"] for a in op["allocations"]] == [3811, 1905]  # 5716 au total


def test_budget_line_prediction(client: TestClient, household: dict[str, Any]) -> None:
    """Prédiction d'après les opérations classées : libellé proche, et montant proche pour
    départager un même commerçant classé sur deux lignes."""
    from escarcelle.imports.service import Predictor
    from tests.conftest import database

    auth, lines = household["auth"], household["lines"]
    for origin, amount, line in (
        ("Pharmacie du Gué", 2088, "health"),
        ("Intermarché", 8820, "groceries"),
        ("Intermarché", 7001, "groceries"),
        ("Intermarché", 1200, "pet_food"),
        ("Intermarché", 1150, "pet_food"),
    ):
        client.post(
            f"{API}/operations",
            json={
                "date": "2026-11-01",
                "direction": "out",
                "kind": "expense",
                "amount": amount,
                "origin": origin,
                "allocations": [{"budget_line_id": lines[line], "amount": amount}],
            },
            headers=auth,
        )
    with database(client).session() as session:
        predictor = Predictor(session)
        assert predictor.predict("pharmacie du g", -1500)[0] == lines["health"]
        assert predictor.predict("intermarche", -7500)[0] == lines["groceries"]
        assert predictor.predict("intermarche", -1180)[0] == lines["pet_food"]
        assert predictor.predict("cinema pathe", -1200) == (None, 0)
        assert predictor.predict("intermarche", 1200) == (None, 0)  # pas de rentrée connue


def test_bills_as_merge_targets_and_rescan(client: TestClient, household: dict[str, Any]) -> None:
    """Une facture due et non payée est proposée à la fusion ; « Analyser à nouveau » prend en
    compte une facture ajoutée après l'import, sans toucher aux lignes déjà traitées."""
    auth, lines = household["auth"], household["lines"]
    imp = upload(client, auth, "releve_joint.csv", household["joint"])
    edf, salary = by_label(imp, "EDF"), by_label(imp, "SALAIRE")
    assert edf["status"] == "new" and edf["bill_candidates"] == []
    client.post(
        f"{API}/imports/{imp['id']}/lines/{salary['id']}/resolve",
        json={"action": "ignored"},
        headers=auth,
    )
    bill = client.post(
        f"{API}/recurring",
        json={
            "name": "EDF",
            "amount": 7000,  # estimé : 64,00 € à ± 20 %
            "estimated": True,
            "anchor_date": "2026-10-18",
            "budget_line_id": lines["energy"],
        },
        headers=auth,
    ).json()["id"]
    # Abonnement au montant exact, échéance la veille du débit, libellé sans rapport.
    box = client.post(
        f"{API}/recurring",
        json={"name": "Box", "amount": 4250, "anchor_date": "2026-10-21", "account_id": None},
        headers=auth,
    ).json()["id"]

    imp = client.post(f"{API}/imports/{imp['id']}/rescan", headers=auth).json()
    assert imp["rescanned"] == 5  # tout sauf le salaire ignoré
    assert by_label(imp, "SALAIRE")["status"] == "ignored"
    edf = by_label(imp, "EDF")
    assert edf["status"] == "to_confirm" and edf["bill_candidates"] == [bill]
    details = edf["bill_details"][0]
    assert details["name"] == "EDF" and details["due"] == "2026-11-18" and details["estimated"]
    # Achat par carte au montant de la box (42,50 €, dû la veille) : pas son paiement.
    assert by_label(imp, "PIZZERIA")["bill_candidates"] == []
    assert by_label(imp, "SALAIRE")["bill_candidates"] == []  # un crédit ne règle pas de facture

    # Fusion avec la facture : paiement lié, sur la ligne de la facture, au montant du relevé.
    r = client.post(
        f"{API}/imports/{imp['id']}/resolve",
        json={"lines": [{"line_id": edf["id"], "action": "bill", "recurring_id": bill}]},
        headers=auth,
    ).json()
    assert r["saved"] == 1 and r["refused"] == []
    edf = by_label(r, "EDF")
    assert edf["status"] == "created"
    op = client.get(f"{API}/operations/{edf['operation_id']}", headers=auth).json()["data"]
    assert op["recurring_id"] == bill and op["amount"] == 6400
    assert op["allocations"][0]["budget_line_id"] == lines["energy"]

    # Facture payée pour la période : plus proposée à une autre ligne du même mois.
    extended = (FIXTURES / "releve_joint.csv").read_bytes() + (
        "25/11/2026;PRLV SEPA EDF REGULARISATION;64,00;;\r\n"
        "22/11/2026;PRLV SEPA FREE TELECOM;42,50;;\r\n".encode("cp1252")
    )
    nxt = upload(client, auth, "releve_suivant.csv", household["joint"], extended)
    assert by_label(nxt, "REGULARISATION")["bill_candidates"] == []
    # Prélèvement au montant exact de la box, dû la veille : proposé malgré le libellé.
    free = by_label(nxt, "FREE")
    assert free["status"] == "to_confirm" and free["bill_candidates"] == [box]


def test_dashboard_bill_merge_and_rescan(client: TestClient, household: dict[str, Any]) -> None:
    auth, lines = household["auth"], household["lines"]
    client.post(
        f"{API}/recurring",
        json={"name": "EDF", "amount": 6400, "anchor_date": "2026-10-20"},
        headers=auth,
    )
    imp = upload(client, auth, "releve_joint.csv", household["joint"])
    page = client.get(f"/releves/{imp['id']}")
    assert "Analyser à nouveau" in page.text
    assert "Fusionner avec la facture « EDF »" in page.text
    r = client.post(f"/releves/{imp['id']}/analyser", follow_redirects=False)
    assert "ok=rescanned" in r.headers["location"]
    edf = by_label(client.get(f"{API}/imports/{imp['id']}", headers=auth).json(), "EDF")
    bill = edf["bill_candidates"][0]
    # Facture hors budget : la ligne choisie à la revue est prise.
    r = client.post(
        f"/releves/{imp['id']}/enregistrer",
        data={
            "sel": [edf["id"]],
            f"act_{edf['id']}": f"bill:{bill}",
            f"line_{edf['id']}": lines["energy"],
        },
        follow_redirects=False,
    )
    assert "ok=saved" in r.headers["location"], r.headers["location"]
    edf = by_label(client.get(f"{API}/imports/{imp['id']}", headers=auth).json(), "EDF")
    op = client.get(f"{API}/operations/{edf['operation_id']}", headers=auth).json()["data"]
    assert op["recurring_id"] == bill and op["allocations"][0]["budget_line_id"] == lines["energy"]
