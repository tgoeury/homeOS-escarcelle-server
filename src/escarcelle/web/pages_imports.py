"""Relevés de compte dans le dashboard : envoi, revue du rapprochement (S-05)."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from escarcelle.agents import service as agent_service
from escarcelle.api.deps import get_session
from escarcelle.db.models import Operation, StatementImport, StatementLine
from escarcelle.entities import DomainError
from escarcelle.imports import service
from escarcelle.imports.parsers import StatementError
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
    return render(
        request,
        session,
        "import.html",
        active="imports",
        lookups=Lookups(session),
        imp=imp,
        summary=service.import_json(imp, with_lines=False),
        ops=ops,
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


@router.post("/releves/{import_id}/tout-creer", name="import_create_all")
def import_create_all(
    request: Request, import_id: str, session: Session = Depends(get_session)
) -> Response:
    imp = session.get(StatementImport, import_id)
    if imp is not None:
        service.create_all(session, imp, DASHBOARD_DEVICE)
    return redirect(request, "import_detail", import_id=import_id, ok="saved")
