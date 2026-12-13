"""Périodes de budget : semaine du lundi au dimanche, mois, trimestre et année civils."""

from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum


class PeriodType(StrEnum):
    WEEK = "week"
    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"
    CUSTOM = "custom"


@dataclass(frozen=True)
class Window:
    """Intervalle de dates semi-ouvert [start, end)."""

    start: date
    end: date

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"fenêtre vide : {self.start} → {self.end}")

    def contains(self, day: date) -> bool:
        return self.start <= day < self.end

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    @property
    def last_day(self) -> date:
        return self.end - timedelta(days=1)


def _add_months(day: date, months: int) -> date:
    """Premier jour du mois décalé de `months` (day doit être un 1er du mois)."""
    index = day.year * 12 + (day.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def window_for(period: PeriodType, day: date) -> Window:
    """Fenêtre de la période calendaire qui contient `day`."""
    match period:
        case PeriodType.WEEK:
            start = day - timedelta(days=day.weekday())
            return Window(start, start + timedelta(days=7))
        case PeriodType.MONTH:
            start = day.replace(day=1)
            return Window(start, _add_months(start, 1))
        case PeriodType.QUARTER:
            start = date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)
            return Window(start, _add_months(start, 3))
        case PeriodType.YEAR:
            return Window(date(day.year, 1, 1), date(day.year + 1, 1, 1))
        case PeriodType.CUSTOM:
            raise ValueError("une période personnalisée n'a pas de fenêtre calendaire")


def shift(window: Window, period: PeriodType, steps: int) -> Window:
    """Fenêtre décalée de `steps` périodes (négatif : vers le passé)."""
    if period is PeriodType.CUSTOM:
        delta = timedelta(days=window.days * steps)
        return Window(window.start + delta, window.end + delta)
    if period is PeriodType.WEEK:
        delta = timedelta(days=7 * steps)
        return Window(window.start + delta, window.end + delta)
    months = {PeriodType.MONTH: 1, PeriodType.QUARTER: 3, PeriodType.YEAR: 12}[period]
    start = _add_months(window.start, months * steps)
    return Window(start, _add_months(start, months))


def custom_window(starts_on: date, ends_on: date) -> Window:
    """Fenêtre d'une période personnalisée, `ends_on` inclus."""
    return Window(starts_on, ends_on + timedelta(days=1))


def elapsed_days(window: Window, today: date) -> int | None:
    """Jours écoulés de la fenêtre, aujourd'hui compris ; None si elle n'a pas commencé."""
    if today < window.start:
        return None
    return min(window.days, (today - window.start).days + 1)


def div_round(numerator: int, denominator: int) -> int:
    """Division entière arrondie au plus proche, demi-unité éloignée de zéro.

    Aucun flottant : le miroir Kotlin doit reproduire exactement cette règle (et non
    `Math.round`, qui arrondit les demi-unités négatives vers zéro)."""
    sign = -1 if (numerator < 0) != (denominator < 0) else 1
    n, d = abs(numerator), abs(denominator)
    return sign * ((2 * n + d) // (2 * d))


# Nombre de périodes par an : base des conversions d'une limite d'une période à l'autre.
PER_YEAR = {PeriodType.WEEK: 52, PeriodType.MONTH: 12, PeriodType.QUARTER: 4, PeriodType.YEAR: 1}


def scale_amount(amount: int, source: PeriodType, target: PeriodType) -> int:
    """Montant d'une limite ramené d'une période à une autre, via l'année, arrondi au centime
    (ex. 500 €/mois → 1 500 €/trimestre, 6 000 €/an). Période personnalisée exclue."""
    return div_round(amount * PER_YEAR[source], PER_YEAR[target])


def spread_targets(source: PeriodType) -> list[PeriodType]:
    """Périodes remplies par « Appliquer aux autres périodes » : mois, trimestre et année, sauf
    la période d'origine. La semaine n'est jamais remplie (alertes chaque semaine, conversion
    non ronde) ; une période personnalisée n'a pas de durée fixe et ne remplit rien."""
    if source is PeriodType.CUSTOM:
        return []
    return [p for p in (PeriodType.MONTH, PeriodType.QUARTER, PeriodType.YEAR) if p is not source]
