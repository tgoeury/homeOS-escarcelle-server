"""Calculs : état des limites, consommation, équilibre, objectifs, synthèse ; exports."""

import csv
import io
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle import __version__
from escarcelle.api.deps import Caller, get_caller, get_session
from escarcelle.api.schemas import Id
from escarcelle.db.base import current_revision, utcnow
from escarcelle.db.models import Operation
from escarcelle.domain.periods import PeriodType
from escarcelle.entities import ENTITIES, envelope, iso
from escarcelle.services import calc

router = APIRouter(tags=["calculs"])


def _today() -> date:
    return date.today()


@router.get("/budget/status")
def budget_status(
    day: date | None = Query(None, alias="date", description="jour visé (défaut : aujourd'hui)"),
    person_id: Id | None = None,
    session: Session = Depends(get_session),
    _caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    """État de chaque limite active sur sa période contenant `date`."""
    today = _today()
    target = day or today
    return {
        "date": target.isoformat(),
        "limits": calc.budget_status(session, target, today, person_id),
    }


@router.get("/budget/consumption")
def budget_consumption(
    start: date = Query(..., alias="from"),
    end: date = Query(..., alias="to", description="jour exclu"),
    person_id: Id | None = None,
    session: Session = Depends(get_session),
    _caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    """Consommation par ligne sur une période quelconque (visualisation, A-08)."""
    if end <= start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "« to » doit suivre « from »")
    return calc.consumption_report(session, start, end, person_id)


@router.get("/balance")
def balance(
    session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    """Qui doit combien à qui sur les opérations partagées (A-10)."""
    return calc.balance_report(session)


@router.get("/goals/progress")
def goals_progress(
    session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> list[dict[str, Any]]:
    return calc.goals_report(session, _today())


# Nom explicite : « insights » est celui de la page /analyses du dashboard (url_for).
@router.get("/insights", name="api_insights")
def insights(
    period: PeriodType = PeriodType.MONTH,
    day: date | None = Query(None, alias="date"),
    session: Session = Depends(get_session),
    _caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    if period is PeriodType.CUSTOM:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "période personnalisée : /budget/consumption"
        )
    return calc.insights(session, period, day or _today())


@router.get("/export.json", tags=["export"])
def export_json(
    session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    """Toutes les données (hors suppressions), dans le format de la synchro."""
    return {
        "app": "escarcelle",
        "version": __version__,
        "exported_at": iso(utcnow()),
        "revision": current_revision(session),
        "entities": {
            spec.name: [
                envelope(spec, o)
                for o in session.scalars(
                    select(spec.model)
                    .where(spec.model.deleted_at.is_(None))
                    .order_by(spec.model.id)
                )
            ]
            for spec in ENTITIES
        },
    }


@router.get("/export.csv", tags=["export"])
def export_csv(
    start: date | None = Query(None, alias="from"),
    end: date | None = Query(None, alias="to", description="jour exclu"),
    session: Session = Depends(get_session),
    _caller: Caller = Depends(get_caller),
) -> StreamingResponse:
    """Opérations, une ligne par ventilation ; montants signés en euros (« + » / « − »)."""
    snap = calc.snapshot(session, start, end)
    names = {r.id: r.name for r in snap.line_rows.values()}
    query = select(Operation).where(Operation.deleted_at.is_(None)).order_by(Operation.day)
    if start:
        query = query.where(Operation.day >= start)
    if end:
        query = query.where(Operation.day < end)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        ["date", "sens", "nature", "montant", "ligne", "origine", "note", "partagée", "id"]
    )
    for op in session.scalars(query):
        sign = 1 if op.direction == "in" else -1
        parts: list[tuple[str | None, int]] = [
            (a.budget_line_id, a.amount) for a in op.allocations
        ] or [(None, op.amount)]
        for line_id, amount in parts:
            writer.writerow(
                [
                    op.day.isoformat(),
                    op.direction,
                    op.kind,
                    f"{sign * amount / 100:.2f}".replace(".", ","),
                    names.get(line_id or "", ""),
                    op.origin or "",
                    op.note or "",
                    "oui" if op.shared else "non",
                    op.id,
                ]
            )
    name = f"escarcelle-{(start or date(2000, 1, 1)).isoformat()}"
    if end:
        name += f"_{(end - timedelta(days=1)).isoformat()}"
    return StreamingResponse(
        iter(["\ufeff" + buffer.getvalue()]),  # BOM : Excel lit l'UTF-8 correctement
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
    )
