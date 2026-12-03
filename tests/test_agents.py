"""API des agents (phase 8) : clés, intentions, analyseur de secours, événements."""

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from escarcelle.agents.nlp import parse
from escarcelle.agents.service import create_key
from tests.conftest import Phone, database

API = "/api/v1"
TODAY = date(2026, 11, 24)


@pytest.mark.parametrize(
    ("text", "intent", "expected"),
    [
        (
            "23,40 € chez Carrefour, courses",
            "operation.create",
            {"amount_cents": 2340, "origin": "Carrefour", "kind": "expense"},
        ),
        (
            "hier 12 € resto payé par Sam",
            "operation.create",
            {"amount_cents": 1200, "person": "Sam", "date": TODAY - timedelta(days=1)},
        ),
        (
            "Remboursement mutuelle 13 euros",
            "operation.create",
            {"amount_cents": 1300, "kind": "refund"},
        ),
        ("8,50€ pharmacie perso", "operation.create", {"amount_cents": 850, "shared": False}),
        (
            "Combien reste-t-il pour les courses ?",
            "budget.status",
            {"line": "courses", "period": "month"},
        ),
        (
            "How much is left for groceries this week?",
            "budget.status",
            {"line": "groceries", "period": "week"},
        ),
        (
            "Ajoute 50 € à l'objectif vacances",
            "goal.contribute",
            {"goal": "vacances", "amount_cents": 5000},
        ),
        ("Où en est l'objectif vacances ?", "goal.status", {"goal": "vacances"}),
        ("Qui doit combien ?", "balance.get", {}),
        ("Quelles sont les prochaines factures ?", "recurring.upcoming", {}),
        ("Fais-moi le bilan du mois", "insights.summary", {"period": "month"}),
        ("bonjour", "unknown", {}),
    ],
)
def test_fallback_parser(text: str, intent: str, expected: dict[str, Any]) -> None:
    parsed = parse(text, TODAY)
    assert parsed.intent == intent
    for key, value in expected.items():
        assert parsed.params.get(key) == value, (key, parsed.params)


@pytest.fixture
def agent(client: TestClient, phone: Phone) -> dict[str, Any]:
    auth = phone.headers
    lines = {
        x["data"]["seed_key"]: x["id"]
        for x in client.get(f"{API}/budget-lines", headers=auth).json()
    }
    sam = client.post(f"{API}/persons", json={"name": "Sam"}, headers=auth).json()["id"]
    client.post(f"{API}/persons", json={"name": "Alex"}, headers=auth)
    client.post(
        f"{API}/budget-limits",
        json={"budget_line_id": lines["food"], "period": "month", "amount": 10000},
        headers=auth,
    )
    goal = client.post(
        f"{API}/goals", json={"name": "Vacances d'été", "target": 100000}, headers=auth
    ).json()["id"]
    with database(client).session() as session:
        _, raw = create_key(session, "homeos-chatbot")
    return {"key": {"X-API-Key": raw}, "auth": auth, "lines": lines, "sam": sam, "goal": goal}


def send(client: TestClient, agent: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    r = client.post(f"{API}/agents/messages", json=body, headers=agent["key"])
    assert r.status_code == 200, r.text
    reply: dict[str, Any] = r.json()
    return reply


def test_key_required(client: TestClient, agent: dict[str, Any]) -> None:
    assert (
        client.post(f"{API}/agents/messages", json={"kind": "text", "text": "x"}).status_code == 401
    )
    assert (
        client.get(f"{API}/agents/messages", headers={"X-API-Key": "esc_faux"}).status_code == 401
    )


def test_text_creates_operation_idempotently(client: TestClient, agent: dict[str, Any]) -> None:
    body = {
        "id": "msg-1",
        "kind": "text",
        "text": "45,20 € chez Carrefour pour les courses payé par Sam",
        "correlation_id": "conv-7",
    }
    reply = send(client, agent, body)
    assert (
        reply["status"] == "done"
        and reply["in_reply_to"] == "msg-1"
        and reply["correlation_id"] == "conv-7"
    )
    assert "45,20" in reply["text"]
    op = client.get(
        f"{API}/operations/{reply['payload']['operation_id']}", headers=agent["auth"]
    ).json()["data"]
    assert op["source"] == "agent" and op["paid_by"] == agent["sam"]
    assert op["allocations"] == [{"budget_line_id": agent["lines"]["groceries"], "amount": 4520}]
    again = send(client, agent, body)  # rejeu : même réponse, pas de doublon
    assert again["id"] == reply["id"]
    assert len(client.get(f"{API}/operations", headers=agent["auth"]).json()) == 1


def test_ambiguous_request_asks_and_writes_nothing(
    client: TestClient, agent: dict[str, Any]
) -> None:
    reply = send(client, agent, {"kind": "text", "text": "12 € chez Bidule"})
    assert reply["status"] == "needs_clarification"
    assert (
        "ligne de budget" in reply["payload"]["question"]
        and "Alimentation" in reply["payload"]["options"]
    )
    assert client.get(f"{API}/operations", headers=agent["auth"]).json() == []


def test_structured_intents(client: TestClient, agent: dict[str, Any]) -> None:
    created = send(
        client,
        agent,
        {
            "intent": "operation.create",
            "payload": {"amount": "95", "line": "courses", "origin": "Marché", "person": "sam"},
        },
    )
    assert created["status"] == "done"
    status = send(
        client,
        agent,
        {"intent": "budget.status", "payload": {"line": "Alimentation"}, "locale": "en"},
    )
    assert (
        status["status"] == "done" and status["text"].startswith("Food")
    ) or "Alimentation" in status["text"]
    assert status["payload"]["limits"][0]["consumed"] == 9500
    contribution = send(
        client, agent, {"intent": "goal.contribute", "payload": {"goal": "vacances", "amount": 250}}
    )
    assert contribution["status"] == "done"
    goal = send(client, agent, {"kind": "text", "text": "Où en est l'objectif vacances ?"})
    assert goal["payload"]["saved"] == 25000
    balance = send(client, agent, {"intent": "balance.get"})
    assert "doit" in balance["text"]
    assert send(client, agent, {"intent": "nope"})["status"] == "needs_clarification"


def test_events_and_cursor(client: TestClient, agent: dict[str, Any]) -> None:
    send(
        client,
        agent,
        {
            "intent": "operation.create",
            "payload": {"amount": 120, "line": "courses", "date": date.today().isoformat()},
        },
    )
    first = client.get(
        f"{API}/agents/messages", params={"kind": "event"}, headers=agent["key"]
    ).json()
    intents = [m["intent"] for m in first["messages"]]
    assert "budget.exceeded" in intents  # 120 € pour une limite de 100 €
    nxt = client.get(
        f"{API}/agents/messages",
        params={"since": first["cursor"], "kind": "event"},
        headers=agent["key"],
    ).json()
    assert nxt["messages"] == []  # un événement n'est émis qu'une fois


def test_dashboard_keys(client: TestClient) -> None:
    page = client.post("/parametres/agents", data={"name": "chatbot"})
    assert page.status_code == 200 and "esc_" in page.text  # la clé n'est montrée qu'à la création
    assert "esc_" not in client.get("/parametres/agents").text
