"""Relevés de compte dans le dashboard : envoi, revue du rapprochement (S-05)."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from escarcelle.agents import service as agent_service
from escarcelle.api.deps import get_session
from escarcelle.db.models import Operation, Recurring, StatementImport, StatementLine
from escarcelle.entities import DomainError
from escarcelle.i18n import translate
from escarcelle.imports import service
from escarcelle.imports.parsers import StatementError
from escarcelle.services import calc
from escarcelle.web.core import DASHBOARD_DEVICE, Lookups, none_if_empty, redirect, render

router = APIRouter()


@router.get("/releves", response_class=HTMLResponse, name="imports")
def imports(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    rows = session.scalars(
        select(StatementImport).order_by(StatementImport.created_at.desc())
    ).all()
    return render(
        request,
        session,
        "imports.html",
        active="imports",
        lookups=Lookups(session),
        imports=[service.import_json(x, with_lines=False) for x in rows],
    )


@router.post("/releves", name="import_upload")
async def import_upload(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return redirect(request, "imports", err="file")
    content = await upload.read(service_max() + 1)
    try:
        imp = service.import_statement(
            session, upload.filename, content, none_if_empty(str(form.get("account") or "")), None
        )
    except service.DuplicateFile as dup:
        return redirect(request, "import_detail", import_id=dup.existing.id, err="duplicate")
    except (StatementError, DomainError) as exc:
        return redirect(request, "imports", err=str(exc))
    agent_service.emit_import(session, service.import_json(imp, with_lines=False))
    return redirect(request, "import_detail", import_id=imp.id, ok="imported")


def service_max() -> int:
    return 10 * 1024 * 1024


@router.get("/releves/{import_id}", response_class=HTMLResponse, name="import_detail")
def import_detail(
    request: Request, import_id: str, session: Session = Depends(get_session)
) -> HTMLResponse:
    imp = session.get(StatementImport, import_id)
    if imp is None:
        return redirect(request, "imports", err="notfound")  # type: ignore[return-value]
    ids = {x for line in imp.lines for x in [line.operation_id, *line.candidates] if x}
    ops = (
        {op.id: op for op in session.scalars(select(Operation).where(Operation.id.in_(ids)))}
        if ids
        else {}
    )
    bill_ids = {b for line in imp.lines for b in line.bill_candidates}
    bills = (
        {
            r.id: r
            for r in session.scalars(
                select(Recurring).where(Recurring.id.in_(bill_ids), Recurring.deleted_at.is_(None))
            )
        }
        if bill_ids
        else {}
    )
    return render(
        request,
        session,
        "import.html",
        active="imports",
        lookups=Lookups(session),
        imp=imp,
        summary=service.import_json(imp, with_lines=False),
        ops=ops,
        bills=bills,
        bill_due=service.bill_due,
        operation_day=service.operation_day,
    )


@router.post("/releves/{import_id}/lignes/{line_id}", name="import_resolve")
async def import_resolve(
    request: Request, import_id: str, line_id: str, session: Session = Depends(get_session)
) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    line = session.get(StatementLine, line_id)
    if line is None or line.import_id != import_id:
        return redirect(request, "imports", err="notfound")
    try:
        service.resolve(
            session,
            line,
            form.get("action", ""),
            operation_id=none_if_empty(form.get("operation_id")),
            budget_line_id=none_if_empty(form.get("line")),
            shared=(form.get("shared") == "on") if "shared_present" in form else None,
            device_id=DASHBOARD_DEVICE,
        )
    except DomainError as exc:
        return redirect(request, "import_detail", import_id=import_id, err=str(exc))
    return redirect(request, "import_detail", import_id=import_id, ok="saved")


@router.post("/releves/{import_id}/enregistrer", name="import_save")
async def import_save(
    request: Request, import_id: str, session: Session = Depends(get_session)
) -> Response:
    """Enregistre les lignes cochées, chacune selon l'action choisie sur sa ligne."""
    imp = session.get(StatementImport, import_id)
    if imp is None:
        return redirect(request, "imports", err="notfound")
    form = await request.form()
    choices = []
    for line_id in form.getlist("sel"):
        line_id = str(line_id)
        action = str(form.get(f"act_{line_id}") or "")
        action, _, target = action.partition(":")  # « confirm:<opération> », « bill:<facture> »
        choices.append(
            service.Choice(
                line_id,
                action,
                operation_id=none_if_empty(target) if action == "confirm" else None,
                recurring_id=none_if_empty(target) if action == "bill" else None,
                budget_line_id=none_if_empty(str(form.get(f"line_{line_id}") or "")),
                shared=form.get(f"shared_{line_id}") == "on",
            )
        )
    if not choices:
        return redirect(request, "import_detail", import_id=import_id, err="nothing_selected")
    saved, refused = service.resolve_many(session, imp, choices, DASHBOARD_DEVICE)
    if refused:
        detail = " ; ".join(
            f"« {line.label if line else '?'} » : {message}" for line, message in refused
        )
        locale = calc.household(session).locale
        text = translate("web.err_save_partial", locale, saved=saved, detail=detail)
        return redirect(request, "import_detail", import_id=import_id, err=text)
    return redirect(request, "import_detail", import_id=import_id, ok="saved")


@router.post("/releves/{import_id}/analyser", name="import_rescan")
def import_rescan(
    request: Request, import_id: str, session: Session = Depends(get_session)
) -> Response:
    """« Analyser à nouveau » : doublons, factures et lignes de budget des lignes à revoir."""
    imp = session.get(StatementImport, import_id)
    if imp is None:
        return redirect(request, "imports", err="notfound")
    service.rescan(session, imp)
    return redirect(request, "import_detail", import_id=import_id, ok="rescanned")
