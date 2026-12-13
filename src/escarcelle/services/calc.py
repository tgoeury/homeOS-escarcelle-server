"""Calculs sur les données de la base : charge les objets, appelle le module `domain`."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.db.models import (
    HOUSEHOLD_ID,
    Account,
    BudgetLimit,
    BudgetLine,
    Goal,
    GoalEntry,
    Household,
    Person,
    Settlement,
)
from escarcelle.db.models import Operation as OperationRow
from escarcelle.domain import balance as dom_balance
from escarcelle.domain.accounts import Movement, account_balance
from escarcelle.domain.budget import (
    Allocation,
    Direction,
    Kind,
    Limit,
    Line,
    Operation,
    Planned,
    TransferRole,
    consumption,
    limit_status,
    limit_window,
    planned,
)
from escarcelle.domain.goals import goal_progress
from escarcelle.domain.periods import PeriodType, Window, shift, window_for
from escarcelle.domain.sharing import resolve_weights, split_cents
from escarcelle.services.recurring import planned_dues


@dataclass
class Snapshot:
    household: Household
    persons: list[str]
    lines: list[Line]
    line_rows: dict[str, BudgetLine]
    operations: list[Operation]


def household(session: Session) -> Household:
    row = session.get(Household, HOUSEHOLD_ID)
    if row is None:
        raise RuntimeError("foyer absent : la base n'a pas été initialisée")
    return row


def joint_accounts(session: Session, hh: Household) -> frozenset[str]:
    """Comptes joints (sans titulaire), si le foyer fonctionne en mode « compte joint »."""
    if not hh.joint_account_mode:
        return frozenset()
    return frozenset(
        session.scalars(
            select(Account.id).where(Account.deleted_at.is_(None), Account.owner_id.is_(None))
        )
    )


def to_domain(
    row: OperationRow,
    default_split: dict[str, int],
    persons: list[str],
    joint: frozenset[str] = frozenset(),
) -> Operation:
    shares = {s.person_id: s.weight for s in row.shares}
    return Operation(
        id=row.id,
        day=row.day,
        direction=Direction(row.direction),
        kind=Kind(row.kind),
        amount=row.amount,
        shared=row.shared,
        paid_by=row.paid_by,
        allocations=tuple(Allocation(a.budget_line_id, a.amount) for a in row.allocations),
        weights=resolve_weights(shares, default_split, persons) if row.shared and persons else {},
        transfer_role=TransferRole(row.transfer_role) if row.transfer_role else None,
        topup_line_id=row.topup_line_id,
        topup_period=PeriodType(row.topup_period) if row.topup_period else None,
        goal_id=row.goal_id,
        joint=row.account_id is not None and row.account_id in joint,
    )


def snapshot(session: Session, start: date | None = None, end: date | None = None) -> Snapshot:
    """Données utiles aux calculs ; opérations limitées à [start, end) si précisé."""
    hh = household(session)
    persons = list(
        session.scalars(select(Person.id).where(Person.deleted_at.is_(None), Person.active))
    )
    line_rows = {
        r.id: r for r in session.scalars(select(BudgetLine).where(BudgetLine.deleted_at.is_(None)))
    }
    query = select(OperationRow).where(OperationRow.deleted_at.is_(None))
    if start is not None:
        query = query.where(OperationRow.day >= start)
    if end is not None:
        query = query.where(OperationRow.day < end)
    joint = joint_accounts(session, hh)
    ops = [to_domain(r, hh.default_split or {}, persons, joint) for r in session.scalars(query)]
    lines = [Line(r.id, r.parent_id) for r in line_rows.values()]
    return Snapshot(hh, persons, lines, line_rows, ops)


def dues(
    snap: Snapshot, session: Session, window: Window, today: date | None = None
) -> list[Planned]:
    """Échéances à venir sur la fenêtre (factures rattachées à une ligne de budget)."""
    return planned_dues(
        session, window, snap.household.default_split or {}, snap.persons, today or date.today()
    )


def _limit(row: BudgetLimit) -> Limit:
    return Limit(
        id=row.id,
        period=PeriodType(row.period),
        amount=row.amount,
        line_id=row.budget_line_id,
        person_id=row.person_id,
        starts_on=row.starts_on,
        ends_on=row.ends_on,
    )


def window_json(window: Window) -> dict[str, str]:
    return {"start": window.start.isoformat(), "end": window.end.isoformat()}


def budget_status(
    session: Session, day: date, today: date, person_id: str | None = None
) -> list[dict[str, Any]]:
    """État de chaque limite active sur sa période contenant `day`.

    Les limites personnalisées ne figurent que si leur période contient `day`.
    `person_id` restreint aux limites de cette personne (None : toutes).
    """
    rows = session.scalars(
        select(BudgetLimit).where(BudgetLimit.deleted_at.is_(None), BudgetLimit.active)
    ).all()
    limits = [_limit(r) for r in rows if person_id is None or r.person_id == person_id]
    windows = {lim.id: limit_window(lim, day) for lim in limits}
    limits = [lim for lim in limits if windows[lim.id].contains(day)]
    if not limits:
        return []
    start = min(w.start for w in windows.values())
    end = max(w.end for w in windows.values())
    snap = snapshot(session, start, end)
    upcoming = dues(snap, session, Window(start, end), today)
    threshold = snap.household.alert_threshold_pct
    out = []
    for lim in limits:
        status = limit_status(lim, snap.operations, snap.lines, day, today, threshold, upcoming)
        out.append(
            {
                "limit_id": lim.id,
                "budget_line_id": lim.line_id,
                "person_id": lim.person_id,
                "period": lim.period.value,
                "window": window_json(status.window),
                "consumed": status.consumed,
                "base_amount": status.base_amount,
                "topup": status.topup,
                "amount": status.amount,
                "remaining": status.remaining,
                "planned": status.planned,
                "remaining_after_planned": status.remaining_after_planned,
                "state": status.state.value,
                "projected": status.projected,
            }
        )
    return out


def consumption_report(
    session: Session, start: date, end: date, person_id: str | None = None
) -> dict[str, Any]:
    """Consommation par ligne (sous-lignes incluses dans les parentes) sur [start, end)."""
    window = Window(start, end)
    snap = snapshot(session, start, end)
    upcoming = dues(snap, session, window)
    lines = sorted(snap.line_rows.values(), key=lambda r: r.position)
    return {
        "window": window_json(window),
        "person_id": person_id,
        "total": consumption(snap.operations, snap.lines, window, None, person_id),
        "planned": planned(upcoming, snap.lines, window, None, person_id),
        "lines": [
            {
                "budget_line_id": r.id,
                "parent_id": r.parent_id,
                "consumed": consumption(snap.operations, snap.lines, window, r.id, person_id),
                "planned": planned(upcoming, snap.lines, window, r.id, person_id),
            }
            for r in lines
            if r.kind == "expense"
        ],
    }


def balance_report(session: Session) -> dict[str, Any]:
    snap = snapshot(session)
    settlements = [
        dom_balance.Settlement(s.from_person_id, s.to_person_id, s.amount)
        for s in session.scalars(select(Settlement).where(Settlement.deleted_at.is_(None)))
    ]
    result = dom_balance.balances(snap.operations, settlements, snap.persons)
    return {
        "balances": result,
        "suggestions": [s.__dict__ for s in dom_balance.suggest_settlements(result)],
    }


def balance_at(session: Session, account: Account, day: date) -> int | None:
    """Solde du compte au jour `day` depuis son dernier recalage ; None si le compte n'est pas
    recalé ou si le recalage est postérieur à `day` (il ne dit rien d'avant lui)."""
    if account.balance_date is None or account.balance_date > day:
        return None
    rows = session.execute(
        select(OperationRow.day, OperationRow.direction, OperationRow.amount).where(
            OperationRow.deleted_at.is_(None),
            OperationRow.account_id == account.id,
            OperationRow.day > account.balance_date,
            OperationRow.day <= day,
        )
    ).all()
    movements = [Movement(r.day, Direction(r.direction), r.amount) for r in rows]
    return account_balance(account.balance_date, account.balance_amount, movements, day)


def accounts_report(session: Session, today: date) -> list[dict[str, Any]]:
    """Comptes suivis (non archivés, recalés) et leur solde du jour, pour l'accueil."""
    out = []
    accounts = session.scalars(
        select(Account).where(Account.deleted_at.is_(None), Account.archived.is_(False))
    ).all()
    for acc in accounts:
        balance = balance_at(session, acc, today)
        if balance is None:
            continue
        out.append(
            {
                "id": acc.id,
                "name": acc.name,
                "balance": balance,
                "balance_date": acc.balance_date,
            }
        )
    return out


def goals_report(session: Session, today: date) -> list[dict[str, Any]]:
    goals = session.scalars(select(Goal).where(Goal.deleted_at.is_(None))).all()
    entries = session.scalars(select(GoalEntry).where(GoalEntry.deleted_at.is_(None))).all()
    transfers = session.scalars(
        select(OperationRow).where(
            OperationRow.deleted_at.is_(None),
            OperationRow.kind == Kind.TRANSFER.value,
            OperationRow.transfer_role == TransferRole.GOAL.value,
        )
    ).all()
    out = []
    for goal in goals:
        contributions = [e.amount for e in entries if e.goal_id == goal.id]
        contributions += [t.amount for t in transfers if t.goal_id == goal.id]
        p = goal_progress(goal.target, goal.deadline, contributions, today)
        out.append(
            {
                "goal_id": goal.id,
                "saved": p.saved,
                "target": p.target,
                "remaining": p.remaining,
                "ratio": round(p.ratio, 4),
                "reached": p.reached,
                "months_left": p.months_left,
                "monthly_pace": p.monthly_pace,
                "overdue": p.overdue,
            }
        )
    return out


def _incomes(ops: Sequence[Operation], window: Window) -> int:
    return sum(
        op.amount
        for op in ops
        if window.contains(op.day)
        and op.shared
        and (
            op.kind is Kind.INCOME
            or (op.kind is Kind.TRANSFER and op.transfer_role is TransferRole.INCOME)
        )
    )


def insights(session: Session, period: PeriodType, day: date, history: int = 6) -> dict[str, Any]:
    """Synthèse d'une période : dépenses nettes, rentrées, répartition, historique."""
    current = window_for(period, day)
    windows = [shift(current, period, -i) for i in range(history - 1, -1, -1)]
    snap = snapshot(session, windows[0].start, current.end)
    ops, lines = snap.operations, snap.lines
    top_level = sorted(
        (r for r in snap.line_rows.values() if r.parent_id is None and r.kind == "expense"),
        key=lambda r: r.position,
    )
    by_person: dict[str, int] = dict.fromkeys(snap.persons, 0)
    for op in ops:
        if not (current.contains(op.day) and op.shared and op.weights):
            continue
        sign = {Kind.EXPENSE: 1, Kind.REFUND: -1}.get(op.kind)
        if sign is None:
            continue
        for person, part in split_cents(op.amount, op.weights).items():
            by_person[person] = by_person.get(person, 0) + sign * part
    return {
        "period": period.value,
        "window": window_json(current),
        "net_spent": consumption(ops, lines, current),
        "incomes": _incomes(ops, current),
        "by_line": [
            {"budget_line_id": r.id, "consumed": consumption(ops, lines, current, r.id)}
            for r in top_level
        ],
        "by_person": by_person,
        "history": [
            {**window_json(w), "net_spent": consumption(ops, lines, w), "incomes": _incomes(ops, w)}
            for w in windows
        ],
    }
