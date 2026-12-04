"""Dashboard (ADR-004, S-04) : mêmes fonctionnalités que l'app, plus les paramètres globaux.

Pages rendues côté serveur (Jinja2) ; HTMX pour la recherche et les rafraîchissements
partiels. Toute écriture passe par les mêmes règles que l'API (`entities.apply`) et se
propage aux téléphones à leur prochaine synchro.
"""

from typing import Any
from urllib.parse import urlencode

import segno
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from escarcelle.api.deps import get_session, get_settings, public_url
from escarcelle.config import Settings
from escarcelle.db.base import current_revision, utcnow, uuid7
from escarcelle.db.models import Device, Operation, Person
from escarcelle.domain.periods import PeriodType, window_for
from escarcelle.services import calc, pairing
from escarcelle.services import recurring as rec
from escarcelle.web import pages_budget, pages_imports, pages_more, pages_ops
from escarcelle.web.core import Lookups, check_pin, redirect, render, with_cookie, write

open_router = APIRouter(include_in_schema=False)


def _pin(request: Request, settings: Settings = Depends(get_settings)) -> None:
    check_pin(request, settings)


router = APIRouter(include_in_schema=False, dependencies=[Depends(_pin)])


@open_router.get("/pin", response_class=HTMLResponse, name="pin_page")
def pin_page(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    return render(request, session, "pin.html")


@open_router.post("/pin", name="pin_submit")
def pin_submit(
    request: Request,
    pin: str = Form(""),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    if settings.dashboard_pin and pin.strip() == settings.dashboard_pin:
        return with_cookie(RedirectResponse(request.url_for("home"), status_code=303), settings)
    return render(request, session, "pin.html", error="pin")


def monthly_envelope(
    statuses: list[dict[str, Any]], lookups: Lookups, consumption: dict[str, Any]
) -> tuple[int, int, int] | None:
    """(consommé, à venir, limite) du mois : limite globale, sinon somme des limites des lignes
    parentes (consommé et à venir portent alors sur toutes les lignes, comme sur l'app)."""
    month = [s for s in statuses if s["period"] == "month" and s["person_id"] is None]
    glob = next((s for s in month if s["budget_line_id"] is None), None)
    if glob:
        return glob["consumed"], glob["planned"], glob["amount"]
    top = {line.id for line in lookups.top_level()}
    parts = [s for s in month if s["budget_line_id"] in top]
    if not parts:
        return None
    return consumption["total"], consumption["planned"], sum(s["amount"] for s in parts)


@router.get("/", response_class=HTMLResponse, name="home")
def home(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    from datetime import date

    today = date.today()
    lookups = Lookups(session)
    month = window_for(PeriodType.MONTH, today)
    statuses = calc.budget_status(session, today, today)
    consumption = calc.consumption_report(session, month.start, month.end)
    insights = calc.insights(session, PeriodType.MONTH, today)
    balance = calc.balance_report(session)
    recent = session.scalars(
        select(Operation)
        .where(Operation.deleted_at.is_(None))
        .order_by(Operation.day.desc(), Operation.updated_at.desc())
        .limit(8)
    ).all()
    watch = sorted(
        (
            s
            for s in statuses
            if s["period"] == "month"
            and s["person_id"] is None
            and s["budget_line_id"] in {line.id for line in lookups.top_level()}
        ),
        key=lambda s: -(s["consumed"] / s["amount"] if s["amount"] else 1),
    )[:5]
    dues = [d for d in rec.dues(session, today) if not d.paid and d.due and month.contains(d.due)]
    devices = session.scalar(
        select(func.count()).select_from(Device).where(Device.revoked_at.is_(None))
    )
    return render(
        request,
        session,
        "home.html",
        active="home",
        lookups=lookups,
        envelope=monthly_envelope(statuses, lookups, consumption),
        spent=consumption["total"],
        month=month,
        days_left=(month.end - today).days,
        today=today,
        by_person=insights["by_person"],
        balance=balance,
        watch=watch,
        recent=recent,
        dues=dues[:4],
        device_count=devices or 0,
        revision=current_revision(session),
    )


@router.post("/solder", name="settle")
def settle(
    request: Request,
    from_person: str = Form(...),
    to_person: str = Form(...),
    amount: int = Form(...),
    session: Session = Depends(get_session),
) -> Response:
    write(
        session,
        "settlement",
        None,
        uuid7(),
        {
            "from_person_id": from_person,
            "to_person_id": to_person,
            "amount": amount,
            "date": utcnow().date().isoformat(),
        },
    )
    return redirect(request, "home", ok="settled")


# ── Appairage et appareils ───────────────────────────────────────────────────────────────
@router.get("/appairage", response_class=HTMLResponse, name="pairing_page")
def pairing_page(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    return render(request, session, "pairing.html", active="settings", code=None)


@router.post("/appairage", response_class=HTMLResponse, name="pairing_create")
def pairing_create(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """Génère un code (les précédents sont annulés) et l'affiche avec son QR code."""
    new = pairing.create_code(session)
    address = public_url(request, session, settings)
    payload = "escarcelle://pair?" + urlencode({"url": address, "code": new.code})
    # omitsize : viewBox au lieu de width/height fixes, sinon le CSS (220 px) rogne le QR.
    qr_svg = segno.make(payload, error="m").svg_inline(
        scale=6, dark="#161826", light="#ffffff", omitsize=True
    )
    return render(
        request,
        session,
        "pairing.html",
        active="settings",
        code=new.code,
        address=address,
        qr_svg=qr_svg,
        expires=new.expires_at.astimezone(settings.tz).strftime("%H:%M"),
    )


@router.get("/appareils", response_class=HTMLResponse, name="devices_page")
def devices_page(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    names = {p.id: p.name for p in session.scalars(select(Person))}
    devices = [
        {
            "id": d.id,
            "name": d.name,
            "person": names.get(d.person_id or ""),
            "last_seen": d.last_seen_at.astimezone(settings.tz).strftime("%d/%m/%Y %H:%M")
            if d.last_seen_at
            else None,
            "revoked": d.revoked_at is not None,
        }
        for d in session.scalars(select(Device).order_by(Device.created_at.desc()))
    ]
    return render(request, session, "devices.html", active="settings", devices=devices)


@router.post("/appareils/{device_id}/revoquer", name="device_revoke")
def device_revoke(
    request: Request, device_id: str, session: Session = Depends(get_session)
) -> Response:
    pairing.revoke(session, device_id)
    return redirect(request, "devices_page", ok="revoked")


router.include_router(pages_ops.router)
router.include_router(pages_budget.router)
router.include_router(pages_more.router)
router.include_router(pages_imports.router)
