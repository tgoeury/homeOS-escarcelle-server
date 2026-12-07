"""Échéances des factures et abonnements (A-09) — miroir de `core/Recurring.kt` de l'app."""

import calendar
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.db.models import Operation, Recurring
from escarcelle.domain.budget import Planned
from escarcelle.domain.periods import PeriodType, Window, window_for
from escarcelle.domain.sharing import resolve_weights

PERIOD = {
    "weekly": PeriodType.WEEK,
    "monthly": PeriodType.MONTH,
    "quarterly": PeriodType.QUARTER,
    "yearly": PeriodType.YEAR,
}


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    last = calendar.monthrange(year, month + 1)[1]
    return date(year, month + 1, min(day.day, last))


def nth(anchor: date, frequency: str, k: int) -> date:
    """k-ième échéance depuis l'ancre (le 31 donne le 28/29 février puis le 31 mars)."""
    if frequency == "weekly":
        return anchor + timedelta(weeks=k)
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}.get(frequency, 1)
    return _add_months(anchor, months * k)


def occurrences(anchor: date, frequency: str, end: date | None, window: Window) -> list[date]:
    out: list[date] = []
    for k in range(10_000):
        d = nth(anchor, frequency, k)
        if d >= window.end or (end is not None and d > end):
            break
        if d >= window.start:
            out.append(d)
    return out


def next_due(anchor: date, frequency: str, end: date | None, start: date) -> date | None:
    for k in range(10_000):
        d = nth(anchor, frequency, k)
        if end is not None and d > end:
            return None
        if d >= start:
            return d
    return None


def billing_window(frequency: str, day: date) -> Window:
    return window_for(PERIOD.get(frequency, PeriodType.MONTH), day)


def pending(
    anchor: date,
    frequency: str,
    end: date | None,
    paid_days: Iterable[date],
    window: Window,
    today: date,
) -> list[date]:
    """Échéances de la fenêtre encore à payer (ADR-044).

    Une échéance est payée si une opération liée tombe dans sa période de facturation (le mois
    pour une échéance mensuelle…) : un loyer réglé en avance dans le même mois solde
    l'échéance, un loyer réglé le 30 du mois précédent non. Une échéance non payée reste à
    venir jusqu'à la fin de sa période de facturation, même si sa date est passée ; après, elle
    n'est plus attendue.
    """
    days = sorted(set(paid_days))
    out = []
    for d in occurrences(anchor, frequency, end, window):
        billing = billing_window(frequency, d)
        if billing.end > today and not any(billing.contains(p) for p in days):
            out.append(d)
    return out


def planned_dues(
    session: Session,
    window: Window,
    default_split: Mapping[str, int],
    persons: Sequence[str],
    today: date,
) -> list[Planned]:
    """Échéances à venir sur `window` des factures actives rattachées à une ligne de budget."""
    rows = session.scalars(
        select(Recurring).where(
            Recurring.deleted_at.is_(None),
            Recurring.active,
            Recurring.budget_line_id.is_not(None),
        )
    ).all()
    if not rows:
        return []
    paid: dict[str, list[date]] = {}
    for rec_id, day in session.execute(
        select(Operation.recurring_id, Operation.day).where(
            Operation.deleted_at.is_(None), Operation.recurring_id.is_not(None)
        )
    ):
        if rec_id is not None:
            paid.setdefault(rec_id, []).append(day)
    weights = resolve_weights(None, default_split, persons) if persons else {}
    out = []
    for r in rows:
        assert r.budget_line_id is not None
        for d in pending(r.anchor_date, r.frequency, r.end_date, paid.get(r.id, []), window, today):
            out.append(
                Planned(d, r.budget_line_id, r.amount, r.shared, weights if r.shared else {})
            )
    return out


def monthly_equivalent(amount: int, frequency: str) -> int:
    return {"weekly": amount * 52 // 12, "quarterly": amount // 3, "yearly": amount // 12}.get(
        frequency, amount
    )


@dataclass(frozen=True)
class Due:
    recurring: Recurring
    due: date | None  # échéance de la période en cours, sinon la prochaine
    paid_on: date | None

    @property
    def paid(self) -> bool:
        return self.paid_on is not None


def dues(session: Session, today: date) -> list[Due]:
    rows = session.scalars(
        select(Recurring).where(Recurring.deleted_at.is_(None), Recurring.active)
    ).all()
    linked = session.scalars(
        select(Operation).where(Operation.deleted_at.is_(None), Operation.recurring_id.is_not(None))
    ).all()
    out = []
    for r in rows:
        current = occurrences(
            r.anchor_date, r.frequency, r.end_date, billing_window(r.frequency, today)
        )
        paid_on = None
        if current:
            window = billing_window(r.frequency, current[0])
            paid_on = next(
                (o.day for o in linked if o.recurring_id == r.id and window.contains(o.day)), None
            )
        due = current[0] if current else next_due(r.anchor_date, r.frequency, r.end_date, today)
        out.append(Due(r, due, paid_on))
    return sorted(out, key=lambda d: (d.due or date.max, d.recurring.name))


SERVER_DEVICE = "server"  # appareil des écritures du serveur lui-même (échéances, ADR-048)


def payment_in_window(
    session: Session, recurring_id: str, day: date, exclude_id: str | None = None
) -> Operation | None:
    """Opération liée à la facture dans la période de facturation de `day`, s'il y en a une.

    Une échéance se paie une fois par période (ADR-044) : une seconde opération liée dans la
    même période est un doublon (ADR-050).
    """
    r = session.get(Recurring, recurring_id)
    if r is None:
        return None
    window = billing_window(r.frequency, day)
    query = select(Operation).where(
        Operation.deleted_at.is_(None),
        Operation.recurring_id == recurring_id,
        Operation.day >= window.start,
        Operation.day < window.end,
    )
    if exclude_id is not None:
        query = query.where(Operation.id != exclude_id)
    return session.scalars(query.order_by(Operation.day, Operation.id).limit(1)).first()
