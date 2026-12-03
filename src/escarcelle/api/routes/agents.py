"""API des agents homeOS (S-06) : `X-API-Key`, dépôt et lecture de messages."""

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.agents import service
from escarcelle.api.deps import get_session
from escarcelle.db.models import AgentKey, AgentMessage

router = APIRouter(prefix="/agents", tags=["agents"])


def get_agent(
    x_api_key: Annotated[str | None, Header()] = None, session: Session = Depends(get_session)
) -> AgentKey:
    key = service.authenticate(session, x_api_key)
    if key is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "clé d'API absente, invalide ou révoquée (en-tête X-API-Key)",
        )
    return key


class MessageIn(BaseModel):
    """Enveloppe d'un message (architecture.md § 6)."""

    id: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    kind: Literal["intent", "text"] = "intent"
    intent: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    text: Annotated[str, Field(max_length=2000)] | None = None
    correlation_id: Annotated[str, Field(max_length=80)] | None = None
    locale: Literal["fr", "en"] | None = None
    source: Annotated[str, Field(max_length=80)] | None = None


@router.post("/messages")
def post_message(
    body: MessageIn, agent: AgentKey = Depends(get_agent), session: Session = Depends(get_session)
) -> dict[str, Any]:
    """Dépose un message et renvoie la réponse du serveur. Rejouer le même `id` renvoie la
    même réponse sans rien refaire (idempotence)."""
    if body.kind == "intent" and not body.intent:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "intent manquant (ou kind: text)"
        )
    if body.kind == "text" and not body.text:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "text manquant")
    reply = service.handle(session, body.model_dump(), body.source or agent.name, date.today())
    return service.message_json(reply)


@router.get("/messages")
def get_messages(
    since: int = Query(0, ge=0, description="curseur : seq du dernier message lu"),
    direction: Literal["in", "out", "all"] = "out",
    correlation_id: str | None = None,
    kind: Literal["response", "event"] | None = None,
    limit: int = Query(100, ge=1, le=1000),
    agent: AgentKey = Depends(get_agent),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Réponses et événements à partir du curseur. Les événements (budget dépassé, objectif
    atteint, échéance proche, relevé importé) sont calculés au moment de la lecture."""
    service.emit_events(session, date.today())
    query = select(AgentMessage).where(AgentMessage.seq > since)
    if direction != "all":
        query = query.where(AgentMessage.direction == direction)
    if correlation_id:
        query = query.where(AgentMessage.correlation_id == correlation_id)
    if kind:
        query = query.where(AgentMessage.kind == kind)
    rows = session.scalars(query.order_by(AgentMessage.seq).limit(limit)).all()
    return {
        "messages": [service.message_json(m) for m in rows],
        "cursor": rows[-1].seq if rows else since,
    }
