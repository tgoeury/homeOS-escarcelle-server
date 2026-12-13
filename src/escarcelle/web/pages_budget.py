"""Budgets, limites et analyses (A-05 à A-08)."""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.api.deps import get_session
from escarcelle.db.base import uuid7
from escarcelle.db.models import BudgetLimit, Operation
from escarcelle.domain.budget import (
    Limit,
    LimitState,
    consumption,
    descendants,
    limit_status,
    limit_window,
    planned,
)
from escarcelle.domain.periods import (
    PeriodType,
    Window,
    custom_window,
    elapsed_days,
    scale_amount,
    shift,
    spread_targets,
    window_for,
)
from escarcelle.entities import soft_delete
from escarcelle.services import calc
from escarcelle.web.core import (
    DASHBOARD_DEVICE,
    Lookups,
    amount,
    none_if_empty,
    redirect,
    render,
    write,
)

router = APIRouter()
GLOBAL = "global"


def _limits(session: Session) -> list[BudgetLimit]:
    return list(
        session.scalars(
            select(BudgetLimit).where(BudgetLimit.deleted_at.is_(None), BudgetLimit.active)
        )
    )


def _domain(row: BudgetLimit) -> Limit:
    return Limit(
        row.id,
        PeriodType(row.period),
        row.amount,
        row.budget_line_id,
        row.person_id,
        row.starts_on,
        row.ends_on,
    )


@router.get("/budgets", response_class=HTMLResponse, name="budgets")
def budgets(
    request: Request,
    period: str = "month",
    offset: int = 0,
    person: str = "",
    session: Session = Depends(get_session),
) -> HTMLResponse:
    p = PeriodType(period) if period in {"week", "month", "quarter", "year"} else PeriodType.MONTH
    today = date.today()
    window = shift(window_for(p, today), p, offset)
    day = today if window.contains(today) else window.start
    lookups = Lookups(session)
    snap = calc.snapshot(session, window.start, window.end)
    upcoming = calc.dues(snap, session, window, today)
    who = person or None
    threshold = snap.household.alert_threshold_pct
    limits = [_domain(r) for r in _limits(session) if r.period == p.value and r.person_id == who]

    def status(line_id: str | None) -> Any:
        lim = next((x for x in limits if x.line_id == line_id), None)
        return (
            limit_status(lim, snap.operations, snap.lines, day, today, threshold, upcoming)
            if lim
            else None
        )

    rows = []
    for line in lookups.top_level():
        rows.append(
            {
                "line": line,
                "child": False,
                "status": status(line.id),
                "consumed": consumption(snap.operations, snap.lines, window, line.id, who),
            }
        )
        for child in lookups.children(line.id):
            c = consumption(snap.operations, snap.lines, window, child.id, who)
            rows.append({"line": child, "child": True, "status": status(child.id), "consumed": c})
    glob = status(None)
    consumed = consumption(snap.operations, snap.lines, window, None, who)
    totals = budget_totals(rows)
    planned_total = planned(upcoming, snap.lines, window, None, who)
    top_statuses = [r["status"] for r in rows if not r["child"] and r["status"]]
    envelope = glob.amount if glob else (sum(s.amount for s in top_statuses) or None)
    over = sum(
        1 for s in [glob, *[r["status"] for r in rows]] if s and s.state is LimitState.EXCEEDED
    )
    return render(
        request,
        session,
        "budgets.html",
        active="budgets",
        lookups=lookups,
        rows=rows,
        window=window,
        period=p.value,
        offset=offset,
        person=person,
        consumed=consumed,
        totals=totals,
        planned=planned_total,
        envelope=envelope,
        over=over,
        days_left=(window.end - today).days if window.contains(today) else None,
    )


@router.get("/budgets/ligne/{line_id}", response_class=HTMLResponse, name="line_detail")
def line_detail(
    request: Request, line_id: str, session: Session = Depends(get_session)
) -> HTMLResponse:
    lookups = Lookups(session)
    key = None if line_id == GLOBAL else line_id
    if key is not None and key not in lookups.line:
        return redirect(request, "budgets", err="notfound")  # type: ignore[return-value]
    today = date.today()
    snap = calc.snapshot(session)
    rows = [r for r in _limits(session) if r.budget_line_id == key]
    cards = []
    for row in sorted(
        rows, key=lambda r: (r.person_id is not None, list(PeriodType).index(PeriodType(r.period)))
    ):
        lim = _domain(row)
        current = lim.period is not PeriodType.CUSTOM or limit_window(lim, today).contains(today)
        day = today if current else (lim.starts_on or today)
        st = limit_status(
            lim,
            snap.operations,
            snap.lines,
            day,
            today,
            snap.household.alert_threshold_pct,
            calc.dues(snap, session, limit_window(lim, day), today),
        )
        elapsed = elapsed_days(st.window, today)
        cards.append(
            {
                "row": row,
                "status": st,
                "marker": (elapsed or 0) / st.window.days if elapsed else None,
                "days_left": max(0, (st.window.end - today).days),
            }
        )
    month = window_for(PeriodType.MONTH, today)
    covered = None if key is None else descendants(snap.lines, key)
    ops = [
        o
        for o in session.scalars(
            select(Operation)
            .where(
                Operation.deleted_at.is_(None),
                Operation.day >= month.start,
                Operation.day < month.end,
            )
            .order_by(Operation.day.desc())
        )
        if covered is None or any(a.budget_line_id in covered for a in o.allocations)
    ]
    by_person = {
        p.id: consumption(snap.operations, snap.lines, month, key, p.id)
        for p in lookups.active_persons
    }
    return render(
        request,
        session,
        "line.html",
        active="budgets",
        lookups=lookups,
        line=lookups.line.get(key or ""),
        line_id=line_id,
        cards=cards,
        ops=ops,
        by_person=by_person,
        today=today,
    )


def budget_totals(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Ligne « Total » du tableau des budgets.

    Consommé : somme des lignes parentes (leur consommé inclut déjà leurs sous-lignes).
    Limite : celle de chaque ligne parente, ou à défaut la somme des limites de ses sous-lignes.
    """
    consumed = limit = 0
    parent: dict[str, Any] | None = None
    children_limit = 0

    def close() -> int:
        if parent is None:
            return 0
        return parent["status"].amount if parent["status"] else children_limit

    for r in rows:
        if not r["child"]:
            limit += close()
            parent, children_limit = r, 0
            consumed += r["status"].consumed if r["status"] else r["consumed"]
        elif r["status"]:
            children_limit += r["status"].amount
    limit += close()
    return {"consumed": consumed, "limit": limit}


@router.post("/limites", name="limit_save")
async def limit_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = {k: str(v) for k, v in (await request.form()).items()}
    line_id = form.get("line_id", GLOBAL)
    limit_id = form.get("id") or None
    try:
        saved = write(
            session,
            "budget_limit",
            session.get(BudgetLimit, limit_id) if limit_id else None,
            limit_id or uuid7(),
            {
                "budget_line_id": None if line_id == GLOBAL else line_id,
                "person_id": none_if_empty(form.get("person")),
                "period": form.get("period", "month"),
                "amount": amount(form.get("amount")),
                "starts_on": none_if_empty(form.get("starts_on"))
                if form.get("period") == "custom"
                else None,
                "ends_on": none_if_empty(form.get("ends_on"))
                if form.get("period") == "custom"
                else None,
            },
        )
        if form.get("spread"):
            assert isinstance(saved, BudgetLimit)
            spread_limit(session, saved)
    except ValueError as exc:
        return redirect(request, "line_detail", line_id=line_id, err=str(exc))
    return redirect(request, "line_detail", line_id=line_id, ok="saved")


def spread_limit(session: Session, source: BudgetLimit) -> None:
    """« Appliquer aux autres périodes » : met la limite des mêmes ligne et portée (foyer ou
    personne) au montant proportionnel pour chaque autre période ; remplace le montant d'une
    limite existante, sinon la crée."""
    period = PeriodType(source.period)
    for target in spread_targets(period):
        existing = next(
            (
                row
                for row in session.scalars(
                    select(BudgetLimit).where(
                        BudgetLimit.deleted_at.is_(None),
                        BudgetLimit.budget_line_id.is_(None)
                        if source.budget_line_id is None
                        else BudgetLimit.budget_line_id == source.budget_line_id,
                        BudgetLimit.person_id.is_(None)
                        if source.person_id is None
                        else BudgetLimit.person_id == source.person_id,
                        BudgetLimit.period == target.value,
                    )
                )
            ),
            None,
        )
        write(
            session,
            "budget_limit",
            existing,
            existing.id if existing else uuid7(),
            {
                "budget_line_id": source.budget_line_id,
                "person_id": source.person_id,
                "period": target.value,
                "amount": scale_amount(source.amount, period, target),
            },
        )


@router.post("/limites/{limit_id}/supprimer", name="limit_delete")
def limit_delete(
    request: Request,
    limit_id: str,
    line_id: str = Form(GLOBAL),
    session: Session = Depends(get_session),
) -> Response:
    row = session.get(BudgetLimit, limit_id)
    if row is not None:
        soft_delete(row, device_id=DASHBOARD_DEVICE)
    return redirect(request, "line_detail", line_id=line_id, ok="deleted")


@router.get("/analyses", response_class=HTMLResponse, name="insights")
def insights(
    request: Request,
    period: str = "month",
    start: str = "",
    end: str = "",
    session: Session = Depends(get_session),
) -> HTMLResponse:
    lookups = Lookups(session)
    today = date.today()
    custom: Window | None = None
    if start and end:
        try:
            custom = custom_window(date.fromisoformat(start), date.fromisoformat(end))
        except ValueError:
            custom = None
    p = PeriodType(period) if period in {"month", "quarter", "year"} else PeriodType.MONTH
    if custom is not None:
        history = [custom]
        previous = shift(custom, PeriodType.CUSTOM, -1)
    else:
        current = window_for(p, today)
        history = [shift(current, p, -i) for i in range(5, -1, -1)]
        previous = history[-2]
    snap = calc.snapshot(session, min(history[0].start, previous.start), history[-1].end)
    ops, lines = snap.operations, snap.lines
    current = history[-1]
    values = [consumption(ops, lines, w) for w in history]
    limits = [_domain(r) for r in _limits(session) if r.person_id is None and r.period == p.value]
    envelope = next((x.amount for x in limits if x.line_id is None), None) or (
        sum(x.amount for x in limits if x.line_id in {line.id for line in lookups.top_level()})
        or None
    )
    breakdown = sorted(
        (
            (
                line,
                consumption(ops, lines, current, line.id),
                consumption(ops, lines, previous, line.id),
            )
            for line in lookups.top_level()
        ),
        key=lambda x: -x[1],
    )
    report = calc.insights(session, p, today) if custom is None else None
    return render(
        request,
        session,
        "insights.html",
        active="insights",
        lookups=lookups,
        history=history,
        values=values,
        vmax=max([*values, envelope or 0, 1]),
        envelope=envelope,
        period=p.value,
        custom=custom,
        breakdown=breakdown,
        spent=values[-1],
        previous_spent=consumption(ops, lines, previous),
        report=report,
        start=start,
        end=end,
    )
