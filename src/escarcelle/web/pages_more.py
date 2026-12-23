"""Objectifs, factures, paramètres globaux, sauvegardes, conflits, exports."""

from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle import profiles
from escarcelle.agents.service import create_key
from escarcelle.api.deps import get_session, get_settings
from escarcelle.api.routes import reports
from escarcelle.config import Settings
from escarcelle.db.base import utcnow, uuid7
from escarcelle.db.models import (
    HOUSEHOLD_ID,
    Account,
    AgentKey,
    AgentMessage,
    BudgetLine,
    Goal,
    GoalEntry,
    Household,
    Person,
    Recurring,
    SyncConflict,
)
from escarcelle.entities import DomainError, soft_delete
from escarcelle.jobs.backup import PREFIX, SUFFIX, create_backup, prune
from escarcelle.services import calc, lines
from escarcelle.services import recurring as rec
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

GOAL_ICONS = [
    "ph-airplane-tilt",
    "ph-lifebuoy",
    "ph-armchair",
    "ph-house",
    "ph-car",
    "ph-gift",
    "ph-heart",
    "ph-graduation-cap",
    "ph-piggy-bank",
    "ph-star",
    "ph-target",
]
LINE_ICONS = [
    "ph-house",
    "ph-lightning",
    "ph-drop",
    "ph-flame",
    "ph-wifi-high",
    "ph-basket",
    "ph-shopping-cart",
    "ph-fork-knife",
    "ph-car",
    "ph-gas-pump",
    "ph-train",
    "ph-first-aid-kit",
    "ph-stethoscope",
    "ph-paw-print",
    "ph-bone",
    "ph-ticket",
    "ph-bag",
    "ph-t-shirt",
    "ph-repeat",
    "ph-device-mobile",
    "ph-television",
    "ph-music-notes",
    "ph-wrench",
    "ph-gift",
    "ph-baby",
    "ph-graduation-cap",
    "ph-book",
    "ph-airplane-tilt",
    "ph-tree",
    "ph-heart",
    "ph-star",
    "ph-briefcase",
    "ph-coins",
    "ph-piggy-bank",
    "ph-bank",
    "ph-dots-three",
]


async def _form(request: Request) -> dict[str, str]:
    return {k: str(v) for k, v in (await request.form()).items()}


# ── Objectifs (A-11) ─────────────────────────────────────────────────────────────────────
@router.get("/objectifs", response_class=HTMLResponse, name="goals")
def goals(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    rows = {g.id: g for g in session.scalars(select(Goal).where(Goal.deleted_at.is_(None)))}
    progress = [
        (rows[p["goal_id"]], p)
        for p in calc.goals_report(session, date.today())
        if p["goal_id"] in rows
    ]
    return render(
        request,
        session,
        "goals.html",
        active="goals",
        lookups=Lookups(session),
        goals=progress,
        icons=GOAL_ICONS,
    )


@router.get("/objectifs/{goal_id}", response_class=HTMLResponse, name="goal_detail")
def goal_detail(
    request: Request, goal_id: str, session: Session = Depends(get_session)
) -> HTMLResponse:
    goal = session.get(Goal, goal_id)
    if goal is None or goal.deleted_at is not None:
        return redirect(request, "goals", err="notfound")  # type: ignore[return-value]
    progress = next(p for p in calc.goals_report(session, date.today()) if p["goal_id"] == goal_id)
    entries = session.scalars(
        select(GoalEntry)
        .where(GoalEntry.goal_id == goal_id, GoalEntry.deleted_at.is_(None))
        .order_by(GoalEntry.day.desc())
    ).all()
    return render(
        request,
        session,
        "goal.html",
        active="goals",
        lookups=Lookups(session),
        goal=goal,
        p=progress,
        entries=entries,
        icons=GOAL_ICONS,
    )


@router.post("/objectifs", name="goal_save")
async def goal_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await _form(request)
    goal_id = form.get("id") or None
    try:
        new_id = goal_id or uuid7()
        write(
            session,
            "goal",
            session.get(Goal, goal_id) if goal_id else None,
            new_id,
            {
                "name": form.get("name", ""),
                "target": amount(form.get("target")),
                "deadline": none_if_empty(form.get("deadline")),
                "person_id": none_if_empty(form.get("person")),
                "icon": none_if_empty(form.get("icon")),
                "note": none_if_empty(form.get("note")),
                "archived": form.get("archived") == "on",
            },
        )
        saved = amount(form.get("saved"), required=False)
        if goal_id is None and saved:
            write(
                session,
                "goal_entry",
                None,
                uuid7(),
                {"goal_id": new_id, "date": date.today().isoformat(), "amount": saved},
            )
    except ValueError as exc:
        return redirect(request, "goals", err=str(exc))
    return redirect(request, "goals", ok="saved")


@router.post("/objectifs/{goal_id}/versement", name="goal_contribute")
async def goal_contribute(
    request: Request, goal_id: str, session: Session = Depends(get_session)
) -> Response:
    form = await _form(request)
    try:
        value = amount(form.get("amount")) or 0
        write(
            session,
            "goal_entry",
            None,
            uuid7(),
            {
                "goal_id": goal_id,
                "date": form.get("date") or date.today().isoformat(),
                "amount": -value if form.get("sign") == "out" else value,
                "person_id": none_if_empty(form.get("person")),
                "note": none_if_empty(form.get("note")),
            },
        )
    except ValueError as exc:
        return redirect(request, "goal_detail", goal_id=goal_id, err=str(exc))
    return redirect(request, "goal_detail", goal_id=goal_id, ok="saved")


@router.post("/versements/{entry_id}/supprimer", name="goal_entry_delete")
def goal_entry_delete(
    request: Request, entry_id: str, session: Session = Depends(get_session)
) -> Response:
    entry = session.get(GoalEntry, entry_id)
    if entry is None:
        return redirect(request, "goals")
    soft_delete(entry, device_id=DASHBOARD_DEVICE)
    return redirect(request, "goal_detail", goal_id=entry.goal_id, ok="deleted")


@router.post("/objectifs/{goal_id}/supprimer", name="goal_delete")
def goal_delete(
    request: Request, goal_id: str, session: Session = Depends(get_session)
) -> Response:
    goal = session.get(Goal, goal_id)
    if goal is not None:
        soft_delete(goal, device_id=DASHBOARD_DEVICE)
    return redirect(request, "goals", ok="deleted")


# ── Factures et abonnements (A-09) ───────────────────────────────────────────────────────
@router.get("/factures", response_class=HTMLResponse, name="bills")
def bills(
    request: Request, edit: str = "", session: Session = Depends(get_session)
) -> HTMLResponse:
    today = date.today()
    dues = rec.dues(session, today)
    month_end = date(today.year + today.month // 12, today.month % 12 + 1, 1)
    editing = session.get(Recurring, edit) if edit else None
    return render(
        request,
        session,
        "bills.html",
        active="bills",
        lookups=Lookups(session),
        dues=dues,
        editing=editing,
        monthly=sum(
            rec.monthly_equivalent(d.recurring.amount, d.recurring.frequency) for d in dues
        ),
        still_due=sum(
            d.recurring.amount
            for d in dues
            if not d.paid and d.due and today.replace(day=1) <= d.due < month_end
        ),
        today=today,
    )


@router.post("/factures", name="bill_save")
async def bill_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await _form(request)
    bill_id = form.get("id") or None
    try:
        write(
            session,
            "recurring",
            session.get(Recurring, bill_id) if bill_id else None,
            bill_id or uuid7(),
            {
                "name": form.get("name", ""),
                "kind": form.get("kind", "bill"),
                "amount": amount(form.get("amount")),
                "estimated": form.get("estimated") == "on",
                "frequency": form.get("frequency", "monthly"),
                "anchor_date": form.get("anchor_date"),
                "end_date": none_if_empty(form.get("end_date")),
                "budget_line_id": none_if_empty(form.get("line")),
                "account_id": none_if_empty(form.get("account")),
                "paid_by": none_if_empty(form.get("paid_by")),
                "shared": form.get("shared") == "on",
                "active": form.get("active", "on") == "on",
                "icon": none_if_empty(form.get("icon")),
            },
        )
    except ValueError as exc:
        return redirect(request, "bills", err=str(exc))
    return redirect(request, "bills", ok="saved")


@router.post("/factures/{bill_id}/payee", name="bill_paid")
def bill_paid(request: Request, bill_id: str, session: Session = Depends(get_session)) -> Response:
    r = session.get(Recurring, bill_id)
    if r is None or r.budget_line_id is None:
        return redirect(request, "bills", err="line")
    try:
        write(
            session,
            "operation",
            None,
            uuid7(),
            {
                "date": date.today().isoformat(),
                "direction": "out",
                "kind": "expense",
                "amount": r.amount,
                "origin": r.name,
                "account_id": r.account_id,
                "paid_by": r.paid_by,
                "shared": r.shared,
                "source": "recurring",
                "recurring_id": r.id,
                "allocations": [{"budget_line_id": r.budget_line_id, "amount": r.amount}],
            },
        )
    except ValueError as exc:  # déjà payée sur la période (ADR-050)
        return redirect(request, "bills", err=str(exc))
    return redirect(request, "bills", ok="paid")


@router.post("/factures/{bill_id}/supprimer", name="bill_delete")
def bill_delete(
    request: Request, bill_id: str, session: Session = Depends(get_session)
) -> Response:
    r = session.get(Recurring, bill_id)
    if r is not None:
        soft_delete(r, device_id=DASHBOARD_DEVICE)
    return redirect(request, "bills", ok="deleted")


# ── Paramètres globaux (S-04) ────────────────────────────────────────────────────────────
@router.get("/parametres", response_class=HTMLResponse, name="settings")
def settings_page(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    lookups = Lookups(session)
    today = datetime.now(settings.tz).date()
    return render(
        request,
        session,
        "settings.html",
        active="settings",
        lookups=lookups,
        balances={a.id: calc.balance_at(session, a, today) for a in lookups.accounts},
        pin_enabled=bool(settings.dashboard_pin),
        homeos_enabled=profiles.enabled(),
        homeos_profiles=profiles.list_all(),
    )


@router.post("/parametres/foyer", name="household_save")
async def household_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await _form(request)
    hh = session.get(Household, HOUSEHOLD_ID)
    split = {
        k[6:]: int(v)
        for k, v in form.items()
        if k.startswith("split_") and v.strip().isdigit() and int(v) > 0
    }
    try:
        write(
            session,
            "household",
            hh,
            HOUSEHOLD_ID,
            {
                "name": form.get("name", ""),
                "currency": form.get("currency", "EUR"),
                "locale": form.get("locale", "fr"),
                "alert_threshold_pct": int(form.get("alert_threshold_pct") or 90),
                "match_tolerance_days": int(form.get("match_tolerance_days") or 3),
                "goal_warning_days": int(form.get("goal_warning_days") or 14),
                "default_split": split if form.get("split_mode") == "custom" else {},
                "public_url": none_if_empty((form.get("public_url") or "").strip()),
                "joint_account_mode": form.get("joint_account_mode") == "on",
            },
        )
    except ValueError as exc:
        return redirect(request, "settings", err=str(exc))
    return redirect(request, "settings", ok="saved")


@router.post("/parametres/personnes", name="person_save")
async def person_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await _form(request)
    pid = form.get("id") or None
    current = session.get(Person, pid) if pid else None
    try:
        write(
            session,
            "person",
            current,
            pid or uuid7(),
            {
                "name": form.get("name", ""),
                "color": None,
                "active": form.get("active") == "on",
                "position": current.position if current else len(Lookups(session).persons),
            },
        )
    except ValueError as exc:
        return redirect(request, "settings", err=str(exc))
    return redirect(request, "settings", ok="saved")


def _link_profile(session: Session, person: Person, profile_id: str | None) -> None:
    """Lie (ou délie, None) une personne à un profil homeOS ; ValueError si refusé."""
    write(
        session,
        "person",
        person,
        person.id,
        {
            "name": person.name,
            "color": person.color,
            "active": person.active,
            "position": person.position,
            "homeos_profile_id": profile_id,
        },
    )


def _live_person(session: Session, person_id: str) -> Person:
    person = session.get(Person, person_id)
    if person is None or person.deleted_at is not None:
        raise HTTPException(404)
    return person


@router.post("/parametres/personnes/{person_id}/profil", name="person_profile_link")
async def person_profile_link(
    request: Request, person_id: str, session: Session = Depends(get_session)
) -> Response:
    """« Lier à un profil homeOS » (ADR-055) ; profil vide = délier."""
    person = _live_person(session, person_id)
    form = await _form(request)
    try:
        _link_profile(session, person, none_if_empty((form.get("profile_id") or "").strip()))
    except ValueError as exc:
        return redirect(request, "settings", err=str(exc))
    return redirect(request, "settings", ok="saved")


@router.post("/parametres/personnes/{person_id}/profil/creer", name="person_profile_create")
def person_profile_create(
    request: Request, person_id: str, session: Session = Depends(get_session)
) -> Response:
    """« Créer le profil homeOS » au nom de la personne, puis l'y lier."""
    person = _live_person(session, person_id)
    created = profiles.create(person.name)
    if created is None:
        return redirect(request, "settings", err="homeos_profile_create")
    try:
        _link_profile(session, person, created["id"])
    except ValueError as exc:
        return redirect(request, "settings", err=str(exc))
    return redirect(request, "settings", ok="saved")


@router.post("/parametres/comptes", name="account_save")
async def account_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await _form(request)
    aid = form.get("id") or None
    try:
        write(
            session,
            "account",
            session.get(Account, aid) if aid else None,
            aid or uuid7(),
            {
                "name": form.get("name", ""),
                "bank": none_if_empty(form.get("bank")),
                "kind": form.get("kind", "checking"),
                "owner_id": none_if_empty(form.get("owner")),
                "iban_hint": none_if_empty(form.get("iban_hint")),
                "archived": form.get("archived") == "on",
            },
        )
    except ValueError as exc:
        return redirect(request, "settings", err=str(exc))
    return redirect(request, "settings", ok="saved")


def _account_fields(acc: Account) -> dict[str, Any]:
    """Champs actuels d'un compte, pour le réécrire en ne changeant que son recalage."""
    return {
        "name": acc.name,
        "bank": acc.bank,
        "kind": acc.kind,
        "owner_id": acc.owner_id,
        "iban_hint": acc.iban_hint,
        "archived": acc.archived,
    }


def _account_balance_page(
    request: Request,
    session: Session,
    acc: Account,
    today: date,
    form: dict[str, str] | None = None,
    error: str | None = None,
) -> HTMLResponse:
    form = form or {}
    gap = None
    if error is None and form.get("action") == "preview":
        day = date.fromisoformat(form["date"])
        computed = calc.balance_at(session, acc, day)
        entered = amount(form.get("amount"))
        if computed is not None and entered is not None:
            gap = {"computed": computed, "gap": entered - computed, "date": day}
    return render(
        request,
        session,
        "account_balance.html",
        active="settings",
        account=acc,
        current=calc.balance_at(session, acc, today),
        today=today,
        form=form,
        gap=gap,
        error=error,
    )


@router.get(
    "/parametres/comptes/{account_id}/solde", response_class=HTMLResponse, name="account_balance"
)
def account_balance_page(
    request: Request,
    account_id: str,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    acc = session.get(Account, account_id)
    if acc is None or acc.deleted_at is not None:
        raise HTTPException(status_code=404)
    return _account_balance_page(request, session, acc, datetime.now(settings.tz).date())


@router.post("/parametres/comptes/{account_id}/solde", name="account_balance_save")
async def account_balance_save(
    request: Request,
    account_id: str,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    """« Ajuster au solde de la banque » : aperçu de l'écart, enregistrement ou retrait."""
    acc = session.get(Account, account_id)
    if acc is None or acc.deleted_at is not None:
        raise HTTPException(status_code=404)
    today = datetime.now(settings.tz).date()
    form = await _form(request)
    action = form.get("action", "save")
    if action == "clear":
        write(
            session,
            "account",
            acc,
            acc.id,
            {**_account_fields(acc), "balance_date": None, "balance_amount": None},
        )
        return redirect(request, "settings", ok="saved")
    try:
        day = date.fromisoformat(form.get("date", ""))
    except ValueError:
        return _account_balance_page(request, session, acc, today, form, error="bad_date")
    if day > today:
        return _account_balance_page(request, session, acc, today, form, error="future_date")
    try:
        cents = amount(form.get("amount"))
    except ValueError as exc:
        return _account_balance_page(request, session, acc, today, form, error=str(exc))
    if action == "preview":
        return _account_balance_page(request, session, acc, today, form)
    try:
        write(
            session,
            "account",
            acc,
            acc.id,
            {**_account_fields(acc), "balance_date": day, "balance_amount": cents},
        )
    except ValueError as exc:
        return _account_balance_page(request, session, acc, today, form, error=str(exc))
    return redirect(request, "settings", ok="saved")


@router.get("/parametres/lignes", response_class=HTMLResponse, name="lines")
def lines_page(
    request: Request, edit: str = "", session: Session = Depends(get_session)
) -> HTMLResponse:
    lookups = Lookups(session)
    return render(
        request,
        session,
        "lines.html",
        active="settings",
        lookups=lookups,
        icons=LINE_ICONS,
        editing=lookups.line.get(edit),
    )


@router.post("/parametres/lignes", name="line_save")
async def line_save(request: Request, session: Session = Depends(get_session)) -> Response:
    form = await _form(request)
    lid = form.get("id") or None
    current = session.get(BudgetLine, lid) if lid else None
    try:
        write(
            session,
            "budget_line",
            current,
            lid or uuid7(),
            {
                "name": form.get("name", ""),
                "kind": form.get("kind", "expense"),
                "parent_id": none_if_empty(form.get("parent")),
                "icon": none_if_empty(form.get("icon")),
                "color": current.color if current else None,
                "position": int(
                    form.get("position")
                    or (current.position if current else len(Lookups(session).lines))
                ),
                "archived": form.get("archived") == "on",
                "seed_key": current.seed_key if current else None,
            },
        )
    except ValueError as exc:
        return redirect(request, "lines", err=str(exc))
    return redirect(request, "lines", ok="saved")


@router.post("/parametres/lignes/{line_id}/supprimer", name="line_delete")
def line_delete(
    request: Request,
    line_id: str,
    reassign_to: str = Form(""),
    archive: str = Form(""),
    session: Session = Depends(get_session),
) -> Response:
    line = session.get(BudgetLine, line_id)
    if line is None:
        return redirect(request, "lines")
    try:
        lines.delete_line(
            session,
            line,
            reassign_to=reassign_to or None,
            archive=archive == "on",
            device_id=DASHBOARD_DEVICE,
            person_id=None,
        )
    except (lines.LineInUse, DomainError) as exc:
        return redirect(request, "lines", err=str(exc))
    return redirect(request, "lines", ok="deleted")


# ── Sauvegardes, conflits, exports ──────────────────────────────────────────────────────
@router.get("/parametres/sauvegardes", response_class=HTMLResponse, name="backups")
def backups(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    files = (
        sorted(settings.backups_dir.glob(f"{PREFIX}*{SUFFIX}"), reverse=True)
        if settings.backups_dir.exists()
        else []
    )
    return render(
        request,
        session,
        "backups.html",
        active="settings",
        files=[(f.name, f.stat().st_size) for f in files],
        settings=settings,
    )


@router.post("/parametres/sauvegardes", name="backup_create")
def backup_create(request: Request, settings: Settings = Depends(get_settings)) -> Response:
    create_backup(settings)
    prune(settings)
    return redirect(request, "backups", ok="saved")


@router.get("/parametres/sauvegardes/{name}", name="backup_download")
def backup_download(name: str, settings: Settings = Depends(get_settings)) -> Response:
    path = settings.backups_dir / name
    if not (
        name.startswith(PREFIX) and name.endswith(SUFFIX) and "/" not in name and path.is_file()
    ):
        return Response(status_code=404)
    return FileResponse(path, media_type="application/gzip", filename=name)


@router.get("/parametres/conflits", response_class=HTMLResponse, name="conflicts")
def conflicts(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    rows = session.scalars(select(SyncConflict).order_by(SyncConflict.at.desc()).limit(200)).all()
    return render(request, session, "conflicts.html", active="settings", rows=rows)


@router.get("/export.json", name="dashboard_export_json")
def export_json(session: Session = Depends(get_session)) -> dict[str, Any]:
    return reports.export_json(session=session, _caller=None)  # type: ignore[arg-type]


@router.get("/export.csv", name="dashboard_export_csv")
def export_csv(
    start: date | None = None, end: date | None = None, session: Session = Depends(get_session)
) -> Response:
    return reports.export_csv(start=start, end=end, session=session, _caller=None)  # type: ignore[arg-type]


# ── API des agents (S-06) ────────────────────────────────────────────────────────────────
def _agents_page(request: Request, session: Session, new_key: str | None = None) -> HTMLResponse:
    keys = session.scalars(select(AgentKey).order_by(AgentKey.created_at.desc())).all()
    messages = session.scalars(
        select(AgentMessage).order_by(AgentMessage.seq.desc()).limit(50)
    ).all()
    return render(
        request,
        session,
        "agents.html",
        active="settings",
        keys=keys,
        messages=messages,
        new_key=new_key,
    )


@router.get("/parametres/agents", response_class=HTMLResponse, name="agent_keys")
def agent_keys(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    return _agents_page(request, session)


@router.post("/parametres/agents", response_class=HTMLResponse, name="agent_key_create")
def agent_key_create(
    request: Request, name: str = Form("agent"), session: Session = Depends(get_session)
) -> HTMLResponse:
    _, raw = create_key(session, name)
    return _agents_page(request, session, new_key=raw)


@router.post("/parametres/agents/{key_id}/revoquer", name="agent_key_revoke")
def agent_key_revoke(
    request: Request, key_id: str, session: Session = Depends(get_session)
) -> Response:
    key = session.get(AgentKey, key_id)
    if key is not None and key.revoked_at is None:
        key.revoked_at = utcnow()
    return redirect(request, "agent_keys", ok="revoked")
