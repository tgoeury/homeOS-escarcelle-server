"""Échéances des factures et abonnements (A-09) — miroir de `core/Recurring.kt` de l'app."""

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.db.models import Operation, Recurring
from escarcelle.domain.periods import PeriodType, Window, window_for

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
