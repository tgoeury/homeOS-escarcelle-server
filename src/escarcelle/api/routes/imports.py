"""Relevés de compte (S-05, A-12) : envoi, analyse, rapprochement, revue."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.agents import service as agent_service
from escarcelle.api.deps import Caller, get_caller, get_session
from escarcelle.api.schemas import Id
from escarcelle.db.models import StatementImport, StatementLine
from escarcelle.entities import DomainError
from escarcelle.imports import service
from escarcelle.imports.parsers import StatementError

router = APIRouter(prefix="/imports", tags=["relevés"])
MAX_BYTES = 10 * 1024 * 1024


@router.post("")
async def upload(
    file: Annotated[UploadFile, File(description="relevé PDF, CSV, OFX ou QIF")],
    account_id: Id | None = Query(None, description="compte du relevé"),
    session: Session = Depends(get_session),
    caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    """Analyse et rapproche un relevé. Renvoyer le même fichier ne crée rien (file d'attente
    du téléphone) : la réponse indique alors `duplicate: true` et l'import existant."""
    content = await file.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, "relevé trop volumineux (10 Mo au plus)"
        )
    try:
        imp = service.import_statement(
            session, file.filename or "releve", content, account_id, caller.person_id
        )
    except service.DuplicateFile as dup:
        return {**service.import_json(dup.existing), "duplicate": True}
    except (StatementError, DomainError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    summary = service.import_json(imp)
    agent_service.emit_import(session, summary)
    return {**summary, "duplicate": False}


@router.get("")
def list_imports(
    session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(StatementImport).order_by(StatementImport.created_at.desc())
    ).all()
    return [service.import_json(x, with_lines=False) for x in rows]


def _import(session: Session, import_id: str) -> StatementImport:
    imp = session.get(StatementImport, import_id)
    if imp is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "relevé introuvable")
    return imp


@router.get("/{import_id}")
def get_import(
    import_id: Id, session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    return service.import_json(_import(session, import_id))


class Resolution(BaseModel):
    action: Literal["confirm", "bill", "create", "personal", "ignored", "new"]
    operation_id: Id | None = None
    budget_line_id: Id | None = None
    shared: bool | None = None
    recurring_id: Id | None = None  # action « bill » : la facture ou l'abonnement réglé


@router.post("/{import_id}/lines/{line_id}/resolve")
def resolve_line(
    import_id: Id,
    line_id: Id,
    body: Resolution,
    session: Session = Depends(get_session),
    caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    line = session.get(StatementLine, line_id)
    if line is None or line.import_id != import_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ligne introuvable")
    try:
        service.resolve(
            session,
            line,
            body.action,
            operation_id=body.operation_id,
            budget_line_id=body.budget_line_id,
            shared=body.shared,
            recurring_id=body.recurring_id,
            device_id=caller.device_id,
            person_id=caller.person_id,
        )
    except DomainError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return service.line_json(line)


class LineResolution(Resolution):
    line_id: Id


class BatchResolution(BaseModel):
    lines: list[LineResolution]


@router.post("/{import_id}/resolve")
def resolve_lines(
    import_id: Id,
    body: BatchResolution,
    session: Session = Depends(get_session),
    caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    """Enregistre d'un coup les lignes cochées à la revue. Une ligne refusée n'empêche pas les
    autres : `refused` donne son identifiant et le motif ; l'import est renvoyé à jour."""
    imp = _import(session, import_id)
    saved, refused = service.resolve_many(
        session,
        imp,
        [service.Choice(**x.model_dump()) for x in body.lines],
        caller.device_id,
        caller.person_id,
    )
    session.refresh(imp)
    return {
        "saved": saved,
        "refused": [
            {"line_id": line.id if line else None, "message": message} for line, message in refused
        ],
        **service.import_json(imp),
    }


@router.post("/{import_id}/rescan")
def rescan(
    import_id: Id, session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    """Analyse à nouveau les lignes encore à revoir (doublons, factures, ligne de budget) ;
    renvoie l'import à jour et `rescanned`, le nombre de lignes analysées."""
    imp = _import(session, import_id)
    count = service.rescan(session, imp)
    session.refresh(imp)
    return {"rescanned": count, **service.import_json(imp)}


@router.post("/{import_id}/create-all")
def create_all(
    import_id: Id, session: Session = Depends(get_session), caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    """Crée les opérations de toutes les lignes nouvelles qui ont une ligne de budget suggérée."""
    imp = _import(session, import_id)
    created = service.create_all(session, imp, caller.device_id, caller.person_id)
    return {"created": created, **service.import_json(imp)}
