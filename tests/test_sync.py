"""Synchronisation à deux téléphones, coupures comprises (critère de sortie de la phase 1)."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from escarcelle.db.base import current_revision, uuid7
from escarcelle.db.models import SyncConflict
from tests.conftest import Phone, database

# Dans le futur : plus récent que les objets créés au démarrage du serveur de test,
# quelle que soit l'heure à laquelle les tests tournent.
T0 = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)


def at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def upsert(entity: str, obj_id: str, minutes: float, **data: Any) -> dict[str, Any]:
    return {"entity": entity, "id": obj_id, "op": "upsert", "updated_at": at(minutes), "data": data}


def delete(entity: str, obj_id: str, minutes: float) -> dict[str, Any]:
    return {"entity": entity, "id": obj_id, "op": "delete", "updated_at": at(minutes)}


def groceries(phone: Phone) -> str:
    return next(x["id"] for x in phone.live("budget_line") if x["data"]["seed_key"] == "groceries")


def expense(
    line: str, amount: int, paid_by: str | None = None, note: str | None = None
) -> dict[str, Any]:
    return {
        "date": "2026-11-24",
        "direction": "out",
        "kind": "expense",
        "amount": amount,
        "paid_by": paid_by,
        "note": note,
        "allocations": [{"budget_line_id": line, "amount": amount}],
    }


def revision(client: TestClient) -> int:
    with database(client).session() as session:
        return current_revision(session)


def test_initial_sync_receives_seed(phone: Phone) -> None:
    phone.sync_all()
    assert len(phone.live("budget_line")) == 20
    assert len(phone.live("household")) == 1
    assert phone.sync()["changes"] == []  # rien de neuf


def test_changes_flow_between_phones(client: TestClient) -> None:
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    b.sync_all()
    alex, op = uuid7(), uuid7()
    result = a.sync(
        [
            # Ordre volontairement inversé : le serveur applique les références d'abord.
            upsert("operation", op, 1, **expense(groceries(a), 4250, paid_by=alex)),
            upsert("person", alex, 1, name="Alex"),
        ],
        person_id=alex,
    )
    assert [r["status"] for r in result["results"]] == ["applied", "applied"]
    assert result["changes"] == []  # ses propres modifications ne lui reviennent pas

    b.sync()
    assert b.store[("operation", op)]["data"]["amount"] == 4250
    assert b.store[("operation", op)]["meta"]["updated_by"] == alex
    assert b.store[("operation", op)]["meta"]["device_id"] == a.device_id
    assert b.get("/devices/me")["person_id"] is None
    assert a.get("/devices/me")["person_id"] == alex  # le serveur sait qui utilise A


def test_lost_response_is_idempotent(client: TestClient) -> None:
    """Le serveur applique le lot mais la réponse se perd : le téléphone le renvoie."""
    a = Phone(client, "A")
    a.sync_all()
    op = uuid7()
    batch = [upsert("operation", op, 1, **expense(groceries(a), 1000))]
    cursor = a.cursor
    a.sync(batch)
    before = revision(client)

    a.cursor = cursor  # le téléphone n'a jamais reçu la réponse
    again = a.sync(batch)
    assert again["results"][0]["status"] == "applied"
    assert revision(client) == before  # rien n'a été réécrit
    ops = a.get("/operations")
    assert len(ops) == 1


def test_last_write_wins_both_orders(client: TestClient) -> None:
    """Même opération modifiée hors ligne sur deux téléphones : la plus récente gagne,
    quel que soit l'ordre d'arrivée, et la perdante est journalisée."""
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    line = groceries(a)
    for first, second in ((a, b), (b, a)):
        op = uuid7()
        first.sync([upsert("operation", op, 0, **expense(line, 1000, note="créée"))])
        second.sync_all()
        # Hors ligne : `first` modifie à t+5, `second` à t+9 (plus récent).
        older = upsert("operation", op, 5, **expense(line, 1500, note="ancienne"))
        newer = upsert("operation", op, 9, **expense(line, 1900, note="récente"))
        # `second` (récente) se reconnecte en premier, puis `first` (ancienne).
        assert second.sync([newer])["results"][0]["status"] == "applied"
        lost = first.sync([older])["results"][0]
        assert lost["status"] == "stale"
        assert lost["current"]["data"]["note"] == "récente"
        assert a.get(f"/operations/{op}")["data"]["amount"] == 1900

    # Ordre inverse : l'ancienne arrive d'abord, puis la récente l'écrase normalement.
    op = uuid7()
    a.sync([upsert("operation", op, 0, **expense(line, 1000))])
    assert (
        a.sync([upsert("operation", op, 5, **expense(line, 1500))])["results"][0]["status"]
        == "applied"
    )
    assert (
        b.sync([upsert("operation", op, 9, **expense(line, 1900))])["results"][0]["status"]
        == "applied"
    )
    assert a.get(f"/operations/{op}")["data"]["amount"] == 1900

    with database(client).session() as session:
        assert session.query(SyncConflict).count() == 2


def test_delete_propagates(client: TestClient) -> None:
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    op = uuid7()
    a.sync([upsert("operation", op, 1, **expense(groceries(a), 1000))])
    b.sync_all()
    assert len(b.live("operation")) == 1
    a.sync([delete("operation", op, 2)])
    b.sync()
    assert b.live("operation") == []
    assert b.store[("operation", op)]["meta"]["deleted_at"] is not None


def test_invalid_change_does_not_block_batch(client: TestClient) -> None:
    a = Phone(client, "A")
    a.sync_all()
    good, bad, ghost = uuid7(), uuid7(), uuid7()
    result = a.sync(
        [
            upsert("operation", bad, 1, **{**expense(groceries(a), 1000), "amount": 7}),
            upsert("operation", ghost, 1, **expense(uuid7(), 500)),  # ligne inexistante
            upsert("operation", good, 1, **expense(groceries(a), 1000)),
            upsert("unknown", uuid7(), 1, name="x"),
        ]
    )
    statuses = {r["id"]: r for r in result["results"]}
    assert statuses[good]["status"] == "applied"
    assert statuses[bad]["status"] == "invalid" and "ventilations" in statuses[bad]["error"]
    assert statuses[ghost]["status"] == "invalid" and "introuvable" in statuses[ghost]["error"]
    assert len(a.get("/operations")) == 1


def test_pagination_never_splits_a_revision(client: TestClient) -> None:
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    line = groceries(a)
    for i in range(12):
        a.sync([upsert("operation", uuid7(), i, **expense(line, 100 + i))])
    pages = 0
    while True:
        page = b.sync(limit=5)
        pages += 1
        if not page["has_more"]:
            break
    assert pages >= 3
    assert len(b.live("operation")) == 12
    assert len(b.live("budget_line")) == 20  # la révision initiale (21 objets) est entière


def test_interrupted_pull_resumes_from_cursor(client: TestClient) -> None:
    """Coupure entre deux pages : reprendre depuis le dernier curseur conservé suffit,
    et retirer une page déjà reçue ne crée aucun doublon."""
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    for i in range(6):
        a.sync([upsert("operation", uuid7(), i, **expense(groceries(a), 100))])
    b.sync(limit=5)  # première page reçue
    saved = b.cursor
    b.sync(limit=5)  # deuxième page « perdue » : le téléphone n'a pas sauvé le curseur
    b.cursor = saved
    b.sync_all(limit=5)
    assert len(b.live("operation")) == 6


def test_household_rules(client: TestClient) -> None:
    a = Phone(client, "A")
    a.sync_all()
    household = a.live("household")[0]
    wrong = a.sync([upsert("household", uuid7(), 1, **household["data"])])["results"][0]
    assert wrong["status"] == "invalid"
    removal = a.sync([delete("household", household["id"], 1)])["results"][0]
    assert removal["status"] == "invalid"
    renamed = a.sync(
        [upsert("household", household["id"], 1, **{**household["data"], "name": "Maison"})]
    )
    assert renamed["results"][0]["status"] == "applied"


def test_attachment_flow(client: TestClient) -> None:
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    op, att = uuid7(), uuid7()
    a.sync(
        [
            upsert("operation", op, 1, **expense(groceries(a), 1000)),
            upsert(
                "attachment", att, 1, operation_id=op, mime="image/jpeg", original_name="ticket.jpg"
            ),
        ]
    )
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 2048
    r = client.put(f"/api/v1/attachments/{att}/file", content=b"%PDF-1.7", headers=a.headers)
    assert r.status_code == 415  # le contenu ne correspond pas au type annoncé
    r = client.put(f"/api/v1/attachments/{att}/file", content=jpeg, headers=a.headers)
    assert r.status_code == 200 and r.json()["meta"]["has_file"] is True

    b.sync_all()
    assert b.store[("attachment", att)]["meta"]["size"] == len(jpeg)
    download = client.get(f"/api/v1/attachments/{att}/file", headers=b.headers)
    assert download.content == jpeg
    assert client.get(f"/api/v1/attachments/{uuid7()}/file", headers=b.headers).status_code == 404


def test_second_payment_of_a_due_is_ignored(client: TestClient) -> None:
    """Une seconde opération liée à une échéance déjà payée sur la période est ignorée : le
    téléphone reçoit une version supprimée de son opération (ADR-050)."""
    a, b = Phone(client, "A"), Phone(client, "B")
    a.sync_all()
    b.sync_all()
    line = groceries(a)
    bill = uuid7()
    rent = {
        "name": "Loyer",
        "amount": 90000,
        "frequency": "monthly",
        "anchor_date": "2026-01-05",
        "budget_line_id": line,
    }
    paid = {**expense(line, 90000), "date": "2026-12-05", "recurring_id": bill}
    first, second = uuid7(), uuid7()
    a.sync([upsert("recurring", bill, 0, **rent), upsert("operation", first, 1, **paid)])

    # B, resté hors ligne, marque aussi l'échéance payée le 7.
    change = upsert("operation", second, 2, **{**paid, "date": "2026-12-07"})
    result = b.sync([change])["results"][0]
    assert result["status"] == "stale"
    assert result["current"]["meta"]["deleted_at"] is not None
    assert result["current"]["meta"]["device_id"] == "server"

    def linked() -> list[str]:
        ops = a.get("/operations")
        return [o["id"] for o in ops if o["data"]["recurring_id"] == bill]

    assert linked() == [first]
    with database(client).session() as session:
        conflict = session.query(SyncConflict).filter_by(entity_id=second).one()
        assert conflict.winning_device_id == "server"

    # Renvoi du même lot (réponse perdue) : toujours ignorée.
    assert b.sync([change])["results"][0]["status"] == "stale"
    assert linked() == [first]

    # Le mois suivant, c'est une nouvelle période : acceptée.
    january = upsert("operation", uuid7(), 3, **{**paid, "date": "2027-01-05"})
    assert b.sync([january])["results"][0]["status"] == "applied"


# ── Recalage des comptes (solde par recalage) ────────────────────────────────────────────
def _account(phone: Phone, account_id: str) -> dict[str, Any]:
    """État retenu par le serveur (un téléphone ne reçoit pas ses propres envois)."""
    data: dict[str, Any] = phone.get(f"/accounts/{account_id}")["data"]
    return data


def test_account_calibration_syncs(client: TestClient, phone: Phone) -> None:
    other = Phone(client, "Téléphone B")
    acc = uuid7()
    phone.sync(
        [upsert("account", acc, 1, name="Joint", balance_date="2026-12-08", balance_amount=103890)]
    )
    other.sync_all()
    data = other.store[("account", acc)]["data"]
    assert data["balance_date"] == "2026-12-08"
    assert data["balance_amount"] == 103890


def test_old_phone_keeps_calibration(client: TestClient, phone: Phone) -> None:
    acc = uuid7()
    phone.sync(
        [upsert("account", acc, 1, name="Joint", balance_date="2026-12-08", balance_amount=103890)]
    )
    # Téléphone d'une version antérieure : le compte arrive sans les champs du recalage.
    phone.sync([upsert("account", acc, 2, name="Compte commun")])
    data = _account(phone, acc)
    assert data["name"] == "Compte commun"
    assert data["balance_date"] == "2026-12-08"
    assert data["balance_amount"] == 103890


def test_null_clears_calibration(client: TestClient, phone: Phone) -> None:
    acc = uuid7()
    phone.sync(
        [upsert("account", acc, 1, name="Joint", balance_date="2026-12-08", balance_amount=-2000)]
    )
    phone.sync([upsert("account", acc, 2, name="Joint", balance_date=None, balance_amount=None)])
    data = _account(phone, acc)
    assert data["balance_date"] is None
    assert data["balance_amount"] is None
