"""Objectifs d'épargne (A-11) : progression et rythme mensuel conseillé."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class GoalProgress:
    saved: int
    target: int
    remaining: int
    reached: bool
    months_left: int | None
    monthly_pace: int | None
    overdue: bool

    @property
    def ratio(self) -> float:
        return 0.0 if self.target <= 0 else min(1.0, max(0.0, self.saved / self.target))


def months_until(today: date, deadline: date) -> int:
    """Nombre de versements mensuels encore possibles avant l'échéance (au moins 1 si elle
    n'est pas passée) : le mois en cours compte si le jour d'échéance n'est pas dépassé."""
    months = (deadline.year - today.year) * 12 + (deadline.month - today.month)
    if deadline.day >= today.day:
        months += 1
    return max(1, months)


def goal_progress(
    target: int, deadline: date | None, contributions: Iterable[int], today: date
) -> GoalProgress:
    """`contributions` : versements signés (déjà épargné, ajouts, retraits, virements liés)."""
    saved = sum(contributions)
    remaining = max(0, target - saved)
    reached = saved >= target
    if deadline is None or reached:
        return GoalProgress(saved, target, remaining, reached, None, None, False)
    if deadline < today:
        return GoalProgress(saved, target, remaining, reached, 0, None, True)
    months = months_until(today, deadline)
    pace = -(-remaining // months)  # arrondi au centime supérieur
    return GoalProgress(saved, target, remaining, reached, months, pace, False)
