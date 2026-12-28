"""Socle du dashboard : rendu, formats selon la langue, icônes, écritures, PIN facultatif."""

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle import __version__, profiles
from escarcelle.config import Settings
from escarcelle.db.base import Synced
from escarcelle.db.models import Account, BudgetLine, Person
from escarcelle.domain.money import AmountError, format_amount, parse_amount
from escarcelle.entities import BY_NAME, DomainError, apply
from escarcelle.i18n import normalize, translate
from escarcelle.services import calc
from escarcelle.sync.engine import _message

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")


def _asset_version() -> str:
    """Empreinte des fichiers statiques, ajoutée à leur adresse (`?v=`) : le navigateur
    recharge le CSS et le JS dès qu'ils changent au lieu de garder l'ancienne copie en cache."""
    digest = hashlib.sha256()
    static = HERE / "static"
    for path in sorted(static.rglob("*")):  # dont homeos/ (copie de la charte homeOS)
        if path.is_file():
            digest.update(path.relative_to(static).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


ASSET_VERSION = _asset_version()
DASHBOARD_DEVICE = "dashboard"


@cache
def _icons() -> dict[str, list[str]]:
    data: dict[str, list[str]] = json.loads((HERE / "icons.json").read_text())
    return data


def icon(name: str | None, size: int = 18, cls: str = "icon") -> Markup:
    paths = _icons().get(name or "") or _icons()["ph-dots-three"]
    body = "".join(f'<path d="{d}"/>' for d in paths)
    return Markup(
        f'<svg class="{cls}" width="{size}" height="{size}" viewBox="0 0 256 256" '
        f'fill="currentColor" aria-hidden="true">{body}</svg>'
    )


class Lookups:
    """Personnes, lignes et comptes, pour les gabarits."""

    def __init__(self, session: Session) -> None:
        self.persons = list(
            session.scalars(
                select(Person).where(Person.deleted_at.is_(None)).order_by(Person.position)
            )
        )
        self.lines = list(
            session.scalars(
                select(BudgetLine)
                .where(BudgetLine.deleted_at.is_(None))
                .order_by(BudgetLine.position)
            )
        )
        self.accounts = list(session.scalars(select(Account).where(Account.deleted_at.is_(None))))
        self.person = {p.id: p for p in self.persons}
        self.line = {line.id: line for line in self.lines}
        self.account = {a.id: a for a in self.accounts}

    @property
    def active_persons(self) -> list[Person]:
        return [p for p in self.persons if p.active]

    def ordered(self, kind: str, include_archived: bool = False) -> list[BudgetLine]:
        live = [x for x in self.lines if x.kind == kind and (include_archived or not x.archived)]
        parents = [x for x in live if x.parent_id is None]
        out: list[BudgetLine] = []
        for parent in parents:
            out.append(parent)
            out.extend(x for x in live if x.parent_id == parent.id)
        return out

    def top_level(self, kind: str = "expense") -> list[BudgetLine]:
        return [x for x in self.lines if x.kind == kind and x.parent_id is None and not x.archived]

    def children(self, parent_id: str) -> list[BudgetLine]:
        return [x for x in self.lines if x.parent_id == parent_id and not x.archived]

    def line_label(self, line_id: str | None) -> str:
        line = self.line.get(line_id or "")
        if line is None:
            return ""
        parent = self.line.get(line.parent_id or "")
        return f"{parent.name} › {line.name}" if parent else line.name


def render(
    request: Request, session: Session, name: str, active: str = "", **ctx: Any
) -> HTMLResponse:
    household = calc.household(session)
    locale = normalize(household.locale)

    def t(key: str, **params: object) -> str:
        return translate(key, locale, **params)

    def money(cents: int | None, show_cents: bool = True) -> str:
        if cents is None:
            return "—"
        text = format_amount(cents, locale, household.currency)
        if not show_cents:
            text = text.replace(",00", "").replace(".00", "")
        return text

    def day(d: date | str | None) -> str:
        if d is None:
            return ""
        d = date.fromisoformat(d) if isinstance(d, str) else d
        month = t(f"month.{d.month}")
        return f"{d.day} {month} {d.year}" if locale == "fr" else f"{month} {d.day}, {d.year}"

    def month_label(d: date) -> str:
        return f"{t(f'month.{d.month}').capitalize()} {d.year}"

    return templates.TemplateResponse(
        request,
        name,
        {
            "locale": locale,
            "t": t,
            "money": money,
            "day": day,
            "month_label": month_label,
            "icon": icon,
            "household": household,
            "active": active,
            "version": __version__,
            "asset_version": ASSET_VERSION,
            "has_route": lambda name: _has_route(request, name),
            # Profils homeOS (ADR-055) : sélecteur du portail, thème par défaut du profil.
            "homeos_picker": Markup(profiles.picker_tag()),
            "profile_theme": profiles.default_theme(request),
            "profile_themes": profiles.THEMES,
            "cozy_themes": profiles.COZY_THEMES,
            "flash": request.query_params.get("ok"),
            "error": ctx.pop("error", None) or request.query_params.get("err"),
            **ctx,
        },
    )


def _has_route(request: Request, name: str) -> bool:
    """Page disponible dans cette version (les phases suivantes en ajoutent)."""
    try:
        request.url_for(name)
    except Exception:
        return False
    return True


def redirect(
    request: Request, route: str, ok: str | None = None, err: str | None = None, **params: Any
) -> RedirectResponse:
    """Redirection après un formulaire, avec un message de confirmation (`ok`) ou d'erreur."""
    url = request.url_for(route, **params)
    if ok:
        url = url.include_query_params(ok=ok)
    if err:
        url = url.include_query_params(err=err)
    return RedirectResponse(url, status_code=303)


def write(
    session: Session, entity: str, obj: Synced | None, obj_id: str, payload: dict[str, Any]
) -> Synced:
    """Crée ou remplace un objet avec les règles de l'API ; lève ValueError (message lisible)."""
    spec = BY_NAME[entity]
    try:
        data = spec.schema.model_validate(payload)
        written = apply(session, spec, obj, obj_id, data, device_id=DASHBOARD_DEVICE)
        session.flush()
    except (ValidationError, DomainError) as exc:
        raise ValueError(_message(exc)) from exc
    return written


def amount(text: str | None, required: bool = True) -> int | None:
    """Montant saisi dans un formulaire → centimes (None si vide et facultatif)."""
    if not text or not text.strip():
        if required:
            raise ValueError("montant manquant")
        return None
    try:
        return parse_amount(text)
    except AmountError as exc:
        raise ValueError(str(exc)) from exc


def none_if_empty(value: Any) -> Any:
    return None if value in ("", None) else value


# ── PIN facultatif (ADR-039) ─────────────────────────────────────────────────────────────
COOKIE = "escarcelle_pin"


def _secret(settings: Settings) -> bytes:
    path = settings.data_dir / "dashboard.secret"
    if not path.exists():
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip().encode()


def pin_token(settings: Settings) -> str:
    pin = (settings.dashboard_pin or "").encode()
    return hmac.new(_secret(settings), b"pin:" + hashlib.sha256(pin).digest(), "sha256").hexdigest()


def check_pin(request: Request, settings: Settings) -> None:
    """Exige le PIN du dashboard s'il est configuré (cookie posé après saisie)."""
    if not settings.dashboard_pin:
        return
    cookie = request.cookies.get(COOKIE, "")
    if not hmac.compare_digest(cookie, pin_token(settings)):
        raise HTTPException(status_code=303, headers={"Location": str(request.url_for("pin_page"))})


def with_cookie(response: Response, settings: Settings) -> Response:
    response.set_cookie(
        COOKIE, pin_token(settings), max_age=3600 * 24 * 365, httponly=True, samesite="strict"
    )
    return response


Handler = Callable[..., Any]
