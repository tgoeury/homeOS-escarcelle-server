"""Dashboard (ADR-004, S-04) : mêmes fonctionnalités que l'app, plus les paramètres globaux.

Pages rendues côté serveur (Jinja2) ; HTMX pour la recherche et les rafraîchissements
partiels. Toute écriture passe par les mêmes règles que l'API (`entities.apply`) et se
propage aux téléphones à leur prochaine synchro.
"""

from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import segno
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from escarcelle.api.deps import get_session, get_settings, public_url
from escarcelle.config import Settings
from escarcelle.db.base import current_revision, utcnow, uuid7
from escarcelle.db.models import Device, Operation, Person
from escarcelle.domain.periods import PeriodType, window_for
from escarcelle.jobs import apk_mirror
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
def home(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    from datetime import date

    today = date.today()
    lookups = Lookups(session)
    month = window_for(PeriodType.MONTH, today)
    statuses = calc.budget_status(session, today, today)
    consumption = calc.consumption_report(session, month.start, month.end)
    balance = calc.balance_report(session)
    accounts = calc.accounts_report(session, datetime.now(settings.tz).date())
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
        accounts=accounts,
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
    latest = apk_mirror.current(settings)
    devices = [
        {
            "id": d.id,
            "name": d.name,
            "person": names.get(d.person_id or ""),
            "last_seen": d.last_seen_at.astimezone(settings.tz).strftime("%d/%m/%Y %H:%M")
            if d.last_seen_at
            else None,
            "revoked": d.revoked_at is not None,
            **_app_version(d, latest),
        }
        for d in session.scalars(select(Device).order_by(Device.created_at.desc()))
    ]
    return render(request, session, "devices.html", active="settings", devices=devices)


def _app_version(device: Device, latest: apk_mirror.ApkInfo | None) -> dict[str, Any]:
    """Version de l'appli du téléphone, et s'il a la dernière copiée sur le serveur."""
    return {
        "app_version": device.app_version_name,
        "app_outdated": latest is not None
        and device.app_version_code is not None
        and device.app_version_code < latest.version_code,
    }


@router.post("/appareils/{device_id}/revoquer", name="device_revoke")
def device_revoke(
    request: Request, device_id: str, session: Session = Depends(get_session)
) -> Response:
    pairing.revoke(session, device_id)
    return redirect(request, "devices_page", ok="revoked")


# ── Appli Android (ADR-047) ─────────────────────────────────────────────────────────────
def _local_time(iso: str | None, settings: Settings) -> str | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).astimezone(settings.tz).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return None


@router.get("/application", response_class=HTMLResponse, name="app_android")
def app_android(
    request: Request,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    info = apk_mirror.current(settings)
    status = apk_mirror.last_status(settings)
    qr_svg = download_url = None
    if info is not None:
        download_url = public_url(request, session, settings) + str(
            request.url_for("app_android_apk").path
        )
        qr_svg = segno.make(download_url, error="m").svg_inline(
            scale=6, dark="#161826", light="#ffffff", omitsize=True
        )
    devices = [
        {"name": d.name, **_app_version(d, info)}
        for d in session.scalars(
            select(Device).where(Device.revoked_at.is_(None)).order_by(Device.name)
        )
    ]
    return render(
        request,
        session,
        "app_android.html",
        active="settings",
        info=info,
        published=_local_time(info.published_at if info else None, settings),
        fetched=_local_time(info.fetched_at if info else None, settings),
        checked=_local_time(status.get("checked_at"), settings),
        check_error=status.get("error"),
        mirror_enabled=settings.apk_mirror_enabled,
        repo=settings.apk_github_repo,
        download_url=download_url,
        qr_svg=qr_svg,
        devices=devices,
    )


@router.post("/application/verifier", name="app_android_check")
def app_android_check(request: Request, settings: Settings = Depends(get_settings)) -> Response:
    result = apk_mirror.refresh(settings)
    if not result.ok:
        return redirect(request, "app_android", err=result.error)
    return redirect(request, "app_android", ok="apk_updated" if result.updated else "apk_checked")


@router.get("/application/escarcelle.apk", name="app_android_apk")
def app_android_apk(settings: Settings = Depends(get_settings)) -> Response:
    info = apk_mirror.current(settings)
    if info is None:
        return Response(status_code=404)
    return FileResponse(
        info.path(settings),
        media_type="application/vnd.android.package-archive",
        filename=f"escarcelle-{info.version_name}.apk",
    )


router.include_router(pages_ops.router)
router.include_router(pages_budget.router)
router.include_router(pages_more.router)
router.include_router(pages_imports.router)
