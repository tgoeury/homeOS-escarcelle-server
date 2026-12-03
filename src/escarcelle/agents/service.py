"""Messages des agents : dépôt idempotent, réponse, événements émis par le serveur."""

import hashlib
import secrets
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from escarcelle.agents import intents, nlp
from escarcelle.db.base import utcnow, uuid7
from escarcelle.db.models import AgentKey, AgentMessage
from escarcelle.services import calc
from escarcelle.services import recurring as rec


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_key(session: Session, name: str) -> tuple[AgentKey, str]:
    """Nouvelle clé ; sa valeur n'est montrée qu'une fois."""
    raw = "esc_" + secrets.token_urlsafe(32)
    key = AgentKey(id=uuid7(), name=name.strip()[:80] or "agent", key_hash=digest(raw))
    session.add(key)
    session.flush()
    return key, raw


def authenticate(session: Session, raw: str | None) -> AgentKey | None:
    if not raw:
        return None
    key = session.scalar(select(AgentKey).where(AgentKey.key_hash == digest(raw.strip())))
    if key is None or key.revoked_at is not None:
        return None
    key.last_used_at = utcnow()
    return key


def message_json(m: AgentMessage) -> dict[str, Any]:
    return {
        "seq": m.seq,
        "id": m.id,
        "direction": m.direction,
        "kind": m.kind,
        "source": m.source,
        "intent": m.intent,
        "status": m.status,
        "payload": m.payload,
        "text": m.text,
        "correlation_id": m.correlation_id,
        "in_reply_to": m.in_reply_to,
        "created_at": m.created_at.isoformat(timespec="seconds"),
    }


def handle(session: Session, body: dict[str, Any], source: str, today: date) -> AgentMessage:
    """Traite un message d'agent et renvoie la réponse (déjà existante si l'id est rejoué)."""
    message_id = str(body.get("id") or uuid7())
    existing = session.scalar(
        select(AgentMessage).where(AgentMessage.id == message_id, AgentMessage.direction == "in")
    )
    if existing is not None:
        reply = session.scalar(select(AgentMessage).where(AgentMessage.in_reply_to == message_id))
        if reply is not None:
            return reply
    locale = str(body.get("locale") or calc.household(session).locale)
    kind = body.get("kind", "intent")
    incoming = AgentMessage(
        id=message_id,
        direction="in",
        kind=kind,
        source=source,
        intent=body.get("intent"),
        payload=body.get("payload") or {},
        text=body.get("text"),
        correlation_id=body.get("correlation_id"),
    )
    session.add(incoming)
    session.flush()
    ctx = intents.Context(session, locale, source, today)
    if kind == "text":
        parsed = nlp.parse(str(body.get("text") or ""), today)
        intent, params = parsed.intent, {k: v for k, v in parsed.params.items() if v is not None}
        incoming.intent = intent
    else:
        intent, params = str(body.get("intent") or ""), dict(body.get("payload") or {})
    savepoint = session.begin_nested()
    outcome = intents.run(ctx, intent, params)
    if outcome.status == "done":
        savepoint.commit()
    else:
        savepoint.rollback()  # demande incomplète ou refusée : rien n'est écrit
    reply = AgentMessage(
        id=uuid7(),
        direction="out",
        kind="response",
        source="escarcelle",
        intent=intent,
        status=outcome.status,
        payload={**outcome.result, "understood": params if kind == "text" else None},
        text=outcome.text,
        correlation_id=incoming.correlation_id,
        in_reply_to=message_id,
    )
    session.add(reply)
    session.flush()
    return reply


def _event(session: Session, key: str, intent: str, payload: dict[str, Any], text: str) -> None:
    if session.scalar(select(AgentMessage.seq).where(AgentMessage.event_key == key)):
        return
    try:
        with session.begin_nested():
            session.add(
                AgentMessage(
                    id=uuid7(),
                    direction="out",
                    kind="event",
                    source="escarcelle",
                    intent=intent,
                    status="info",
                    payload=payload,
                    text=text,
                    event_key=key,
                )
            )
    except IntegrityError:
        pass


def emit_events(session: Session, today: date) -> None:
    """Événements pour les agents (budget, objectifs, échéances), chacun émis une seule fois."""
    for s in calc.budget_status(session, today, today):
        if s["person_id"] is None and s["state"] != "ok":
            intent = "budget.exceeded" if s["state"] == "exceeded" else "budget.threshold_reached"
            _event(session, f"{intent}:{s['limit_id']}:{s['window']['start']}", intent, s, intent)
    hh = calc.household(session)
    for g in calc.goals_report(session, today):
        if g["reached"]:
            _event(session, f"goal.reached:{g['goal_id']}", "goal.reached", g, "goal.reached")
        elif g["months_left"] is not None and g["months_left"] <= 1 and not g["overdue"]:
            _event(
                session,
                f"goal.deadline_near:{g['goal_id']}",
                "goal.deadline_near",
                {**g, "warning_days": hh.goal_warning_days},
                "goal.deadline_near",
            )
    for d in rec.dues(session, today):
        if not d.paid and d.due and today <= d.due <= today + timedelta(days=3):
            _event(
                session,
                f"recurring.due:{d.recurring.id}:{d.due.isoformat()}",
                "recurring.due",
                {
                    "recurring_id": d.recurring.id,
                    "name": d.recurring.name,
                    "amount": d.recurring.amount,
                    "due": d.due.isoformat(),
                },
                "recurring.due",
            )


def emit_import(session: Session, summary: dict[str, Any]) -> None:
    _event(
        session,
        f"import.completed:{summary['id']}",
        "import.completed",
        {
            k: summary[k]
            for k in (
                "id",
                "account_id",
                "filename",
                "line_count",
                "duplicate_count",
                "counts",
                "to_review",
            )
        },
        "import.completed",
    )
