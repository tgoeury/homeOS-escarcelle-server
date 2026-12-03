"""Activité et saisie d'une opération (A-01 à A-03, A-08, A-19, A-20)."""

import unicodedata
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.api.deps import get_session
from escarcelle.db.base import uuid7
from escarcelle.db.models import Goal, Operation
from escarcelle.entities import soft_delete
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
PAGE = 50

# Nature présentée dans le formulaire → (sens, nature) de l'API.
NATURES = {
    "expense": ("out", "expense"),
    "refund": ("in", "refund"),
    "income": ("in", "income"),
    "transfer_in": ("in", "transfer"),
    "transfer_out": ("out", "transfer"),
}


def normalize(text: str) -> str:
    ascii_text = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in ascii_text if unicodedata.category(c) != "Mn")


@router.get("/activite", response_class=HTMLResponse, name="activity")
def activity(
    request: Request,
    q: str = "",
    f: str = "all",
    mois: str = "",
    page: int = 1,
    session: Session = Depends(get_session),
) -> HTMLResponse:
    lookups = Lookups(session)
    query = select(Operation).where(Operation.deleted_at.is_(None))
    if mois:
        try:
            start = date.fromisoformat(mois + "-01")
            end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
            query = query.where(Operation.day >= start, Operation.day < end)
        except ValueError:
            pass
    if f == "shared":
        query = query.where(Operation.shared)
    elif f.startswith("acc:"):
        query = query.where(Operation.account_id == f[4:])
    elif f != "all":
        query = query.where(Operation.paid_by == f)
    ops = list(session.scalars(query.order_by(Operation.day.desc(), Operation.updated_at.desc())))
    needle = normalize(q.strip())
    if needle:
        ops = [
            o
            for o in ops
            if any(
                needle in normalize(text)
                for text in [o.origin or "", o.note or ""]
                + [lookups.line_label(a.budget_line_id) for a in o.allocations]
            )
        ]
    net = sum(
        o.amount if o.kind == "expense" else -o.amount if o.kind == "refund" else 0 for o in ops
    )
    total = len(ops)
    shown = ops[(page - 1) * PAGE : page * PAGE]
    groups: dict[date, list[Operation]] = {}
    for o in shown:
        groups.setdefault(o.day, []).append(o)
    return render(
        request,
        session,
        "activity.html",
        active="activity",
        lookups=lookups,
        groups=groups,
        total=total,
        net=net,
        q=q,
        f=f,
        mois=mois,
        page=page,
        pages=max(1, (total + PAGE - 1) // PAGE),
    )


def _form_context(session: Session, op: Operation | None, values: dict[str, Any]) -> dict[str, Any]:
    lookups = Lookups(session)
    goals = list(
        session.scalars(select(Goal).where(Goal.deleted_at.is_(None), Goal.archived.is_(False)))
    )
    return {"lookups": lookups, "op": op, "v": values, "goals": goals}


def _values(op: Operation | None) -> dict[str, Any]:
    if op is None:
        return {
            "nature": "expense",
            "date": date.today().isoformat(),
            "shared": True,
            "rows": [{}, {}, {}],
        }
    nature = op.kind if op.kind != "transfer" else f"transfer_{op.direction}"
    rows = [
        {"line": a.budget_line_id, "amount": f"{a.amount / 100:.2f}".replace(".", ",")}
        for a in op.allocations
    ]
    return {
        "nature": nature,
        "date": op.day.isoformat(),
        "amount": f"{op.amount / 100:.2f}".replace(".", ","),
        "origin": op.origin or "",
        "note": op.note or "",
        "account": op.account_id or "",
        "paid_by": op.paid_by or "",
        "shared": op.shared,
        "shares": {s.person_id: s.weight for s in op.shares},
        "rows": rows + [{}] * max(0, 3 - len(rows)),
        "role": op.transfer_role or "neutral",
        "topup_line": op.topup_line_id or "",
        "topup_period": op.topup_period or "month",
        "goal": op.goal_id or "",
        "counterpart": op.counterpart_account_id or "",
    }


@router.get("/operations/nouvelle", response_class=HTMLResponse, name="operation_new")
def operation_new(
    request: Request, nature: str = "expense", session: Session = Depends(get_session)
) -> HTMLResponse:
    values = _values(None)
    values["nature"] = nature if nature in NATURES else "expense"
    return render(
        request,
        session,
        "operation.html",
        active="activity",
        **_form_context(session, None, values),
    )


@router.get("/operations/{op_id}", response_class=HTMLResponse, name="operation_edit")
def operation_edit(
    request: Request, op_id: str, session: Session = Depends(get_session)
) -> HTMLResponse:
    op = session.get(Operation, op_id)
    if op is None or op.deleted_at is not None:
        return redirect(request, "activity", err="notfound")  # type: ignore[return-value]
    return render(
        request,
        session,
        "operation.html",
        active="activity",
        **_form_context(session, op, _values(op)),
    )


def payload_from_form(form: dict[str, Any], weights: dict[str, str]) -> dict[str, Any]:
    """Champs du formulaire → objet `operation` de l'API (même validation que la synchro)."""
    direction, kind = NATURES.get(form.get("nature", ""), ("out", "expense"))
    total = amount(form.get("amount"))
    allocations = []
    rows = [(form.get(f"line_{i}"), form.get(f"amount_{i}")) for i in range(6)]
    filled = [(line, value) for line, value in rows if line]
    if kind != "transfer":
        if len(filled) == 1 and not (filled[0][1] or "").strip():
            allocations = [{"budget_line_id": filled[0][0], "amount": total}]
        else:
            allocations = [
                {"budget_line_id": line, "amount": amount(value)} for line, value in filled
            ]
    shared = form.get("shared") == "on"
    shares = (
        [
            {"person_id": pid, "weight": int(w)}
            for pid, w in weights.items()
            if w.strip().isdigit() and int(w) > 0
        ]
        if shared
        else []
    )
    role = form.get("role") if kind == "transfer" else None
    return {
        "date": form.get("date"),
        "direction": direction,
        "kind": kind,
        "amount": total,
        "origin": none_if_empty((form.get("origin") or "").strip()),
        "note": none_if_empty((form.get("note") or "").strip()),
        "account_id": none_if_empty(form.get("account")),
        "paid_by": none_if_empty(form.get("paid_by")),
        "shared": shared,
        "source": form.get("source") or "manual",
        "transfer_role": role,
        "counterpart_account_id": none_if_empty(form.get("counterpart"))
        if kind == "transfer"
        else None,
        "topup_line_id": none_if_empty(form.get("topup_line")) if role == "topup" else None,
        "topup_period": form.get("topup_period") if role == "topup" else None,
        "goal_id": none_if_empty(form.get("goal")) if role == "goal" else None,
        "allocations": allocations,
        "shares": shares if len(shares) > 1 else [],
    }


@router.post("/operations/enregistrer", name="operation_save")
async def operation_save(request: Request, session: Session = Depends(get_session)) -> Response:
    raw = await request.form()
    form = {k: str(v) for k, v in raw.items()}
    weights = {k[6:]: v for k, v in form.items() if k.startswith("share_")}
    op_id = form.get("id") or None
    op = session.get(Operation, op_id) if op_id else None
    try:
        payload = payload_from_form(form, weights)
        write(session, "operation", op, op_id or uuid7(), payload)
    except ValueError as exc:
        values = {**_values(op), **form, "shared": form.get("shared") == "on", "shares": weights}
        values["rows"] = [
            {"line": form.get(f"line_{i}"), "amount": form.get(f"amount_{i}")} for i in range(3)
        ]
        return render(
            request,
            session,
            "operation.html",
            active="activity",
            error=str(exc),
            **_form_context(session, op, values),
        )
    return redirect(request, "activity", ok="saved")


@router.post("/operations/{op_id}/supprimer", name="operation_delete")
def operation_delete(
    request: Request, op_id: str, session: Session = Depends(get_session)
) -> Response:
    op = session.get(Operation, op_id)
    if op is not None and op.deleted_at is None:
        soft_delete(op, device_id=DASHBOARD_DEVICE)
    return redirect(request, "activity", ok="deleted")
