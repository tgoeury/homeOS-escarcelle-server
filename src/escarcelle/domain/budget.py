"""Consommation des lignes de budget et état des limites.

Règles (specifications.md § 5, ADR-017, ADR-024, ADR-028, ADR-029) :
- seules les opérations partagées comptent ;
- consommation = dépenses − remboursements, ventilations comprises, sous-lignes incluses ;
- une limite d'une personne compte sa quote-part ;
- une rallonge (virement entrant de rôle « topup ») augmente la limite du foyer visée,
  pour la seule période qui contient sa date ;
- les limites d'une même ligne sont indépendantes, sans report.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from escarcelle.domain.periods import (
    PeriodType,
    Window,
    custom_window,
    div_round,
    elapsed_days,
    window_for,
)
from escarcelle.domain.sharing import split_cents


class Direction(StrEnum):
    IN = "in"
    OUT = "out"


class Kind(StrEnum):
    EXPENSE = "expense"
    REFUND = "refund"
    INCOME = "income"
    TRANSFER = "transfer"


class TransferRole(StrEnum):
    INCOME = "income"
    TOPUP = "topup"
    NEUTRAL = "neutral"
    GOAL = "goal"


class LimitState(StrEnum):
    OK = "ok"
    WARNING = "warning"
    EXCEEDED = "exceeded"


@dataclass(frozen=True)
class Line:
    id: str
    parent_id: str | None = None


@dataclass(frozen=True)
class Allocation:
    line_id: str
    amount: int


@dataclass(frozen=True)
class Operation:
    """Opération réduite à ce dont les calculs ont besoin. `weights` est déjà résolu."""

    id: str
    day: date
    direction: Direction
    kind: Kind
    amount: int
    shared: bool = True
    paid_by: str | None = None
    allocations: tuple[Allocation, ...] = ()
    weights: Mapping[str, int] = field(default_factory=dict)
    transfer_role: TransferRole | None = None
    topup_line_id: str | None = None
    topup_period: PeriodType | None = None
    goal_id: str | None = None


@dataclass(frozen=True)
class Limit:
    id: str
    period: PeriodType
    amount: int
    line_id: str | None = None
    person_id: str | None = None
    starts_on: date | None = None
    ends_on: date | None = None


@dataclass(frozen=True)
class LimitStatus:
    limit_id: str
    window: Window
    consumed: int
    base_amount: int
    topup: int
    state: LimitState
    projected: int | None

    @property
    def amount(self) -> int:
        return self.base_amount + self.topup

    @property
    def remaining(self) -> int:
        return self.amount - self.consumed


def descendants(lines: Iterable[Line], line_id: str) -> set[str]:
    """La ligne et ses sous-lignes (un seul niveau, ADR-018, mais l'algorithme est général)."""
    children: dict[str, list[str]] = {}
    for line in lines:
        if line.parent_id:
            children.setdefault(line.parent_id, []).append(line.id)
    found, stack = set(), [line_id]
    while stack:
        current = stack.pop()
        if current not in found:
            found.add(current)
            stack.extend(children.get(current, []))
    return found


def consumption(
    operations: Iterable[Operation],
    lines: Sequence[Line],
    window: Window,
    line_id: str | None = None,
    person_id: str | None = None,
) -> int:
    """Dépenses moins remboursements, sur la fenêtre, pour une ligne (ou toutes) et une
    personne (ou le foyer). Peut être négatif : remboursement reçu après la dépense."""
    covered = descendants(lines, line_id) if line_id else None
    total = 0
    for op in operations:
        if not op.shared or not window.contains(op.day):
            continue
        if op.kind is Kind.EXPENSE:
            sign = 1
        elif op.kind is Kind.REFUND:
            sign = -1
        else:
            continue
        for alloc in op.allocations:
            if covered is not None and alloc.line_id not in covered:
                continue
            part = alloc.amount
            if person_id is not None:
                part = split_cents(alloc.amount, op.weights).get(person_id, 0) if op.weights else 0
            total += sign * part
    return total


def topups(
    operations: Iterable[Operation], window: Window, period: PeriodType, line_id: str | None
) -> int:
    """Rallonges budgétaires visant cette limite du foyer sur cette fenêtre."""
    return sum(
        op.amount
        for op in operations
        if op.kind is Kind.TRANSFER
        and op.direction is Direction.IN
        and op.transfer_role is TransferRole.TOPUP
        and op.topup_period == period
        and op.topup_line_id == line_id
        and window.contains(op.day)
    )


def limit_window(limit: Limit, day: date) -> Window:
    if limit.period is PeriodType.CUSTOM:
        if limit.starts_on is None or limit.ends_on is None:
            raise ValueError(f"limite personnalisée {limit.id} sans dates")
        return custom_window(limit.starts_on, limit.ends_on)
    return window_for(limit.period, day)


def limit_status(
    limit: Limit,
    operations: Sequence[Operation],
    lines: Sequence[Line],
    day: date,
    today: date,
    alert_threshold_pct: int = 90,
) -> LimitStatus:
    """État de `limit` sur sa période contenant `day` ; la projection utilise `today`."""
    window = limit_window(limit, day)
    consumed = consumption(operations, lines, window, limit.line_id, limit.person_id)
    topup = (
        topups(operations, window, limit.period, limit.line_id) if limit.person_id is None else 0
    )
    amount = limit.amount + topup
    if consumed > amount:
        state = LimitState.EXCEEDED
    elif consumed * 100 >= amount * alert_threshold_pct and consumed > 0:
        state = LimitState.WARNING
    else:
        state = LimitState.OK
    elapsed = elapsed_days(window, today)
    projected = None if elapsed is None else div_round(consumed * window.days, elapsed)
    return LimitStatus(limit.id, window, consumed, limit.amount, topup, state, projected)
