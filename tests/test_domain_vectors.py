"""Exécute les vecteurs de test communs au serveur et à l'app Android (ADR-012)."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from escarcelle.domain.accounts import Movement, account_balance
from escarcelle.domain.balance import Settlement, balances, suggest_settlements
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
    planned,
)
from escarcelle.domain.goals import goal_progress
from escarcelle.domain.labels import normalize_label
from escarcelle.domain.money import AmountError, format_amount, parse_amount
from escarcelle.domain.periods import (
    PeriodType,
    Window,
    div_round,
    elapsed_days,
    scale_amount,
    shift,
    spread_targets,
    window_for,
)
from escarcelle.domain.sharing import resolve_weights, split_cents
from escarcelle.services.recurring import pending

VECTORS = Path(__file__).parent / "test_vectors"


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((VECTORS / name).read_text(encoding="utf-8"))
    assert isinstance(data["version"], int)
    return data


def d(text: str | None) -> date | None:
    return None if text is None else date.fromisoformat(text)


def dd(text: str) -> date:
    return date.fromisoformat(text)


# ── money ────────────────────────────────────────────────────────────────────────────────
MONEY = load("money.json")


@pytest.mark.parametrize("case", MONEY["parse"], ids=lambda c: c["input"])
def test_parse_amount(case: dict[str, Any]) -> None:
    assert parse_amount(case["input"]) == case["cents"]


@pytest.mark.parametrize("text", MONEY["parse_errors"])
def test_parse_amount_errors(text: str) -> None:
    with pytest.raises(AmountError):
        parse_amount(text)


@pytest.mark.parametrize("case", MONEY["format"], ids=lambda c: f"{c['cents']}-{c['locale']}")
def test_format_amount(case: dict[str, Any]) -> None:
    assert format_amount(case["cents"], case["locale"], case["currency"]) == case["text"]


# ── periods ──────────────────────────────────────────────────────────────────────────────
PERIODS = load("periods.json")


@pytest.mark.parametrize("case", PERIODS["window_for"], ids=lambda c: f"{c['period']}-{c['date']}")
def test_window_for(case: dict[str, Any]) -> None:
    window = window_for(PeriodType(case["period"]), dd(case["date"]))
    assert (window.start, window.end) == (dd(case["start"]), dd(case["end"]))


@pytest.mark.parametrize("case", PERIODS["shift"])
def test_shift(case: dict[str, Any]) -> None:
    window = shift(
        Window(dd(case["start"]), dd(case["end"])), PeriodType(case["period"]), case["steps"]
    )
    assert (window.start, window.end) == (dd(case["expected_start"]), dd(case["expected_end"]))


@pytest.mark.parametrize("case", PERIODS["elapsed_days"])
def test_elapsed_days(case: dict[str, Any]) -> None:
    window = Window(dd(case["start"]), dd(case["end"]))
    assert elapsed_days(window, dd(case["today"])) == case["days"]


@pytest.mark.parametrize("case", PERIODS["div_round"])
def test_div_round(case: dict[str, Any]) -> None:
    assert div_round(case["numerator"], case["denominator"]) == case["result"]


@pytest.mark.parametrize("case", PERIODS["scale"], ids=lambda c: f"{c['from']}-{c['to']}")
def test_scale_amount(case: dict[str, Any]) -> None:
    result = scale_amount(case["amount"], PeriodType(case["from"]), PeriodType(case["to"]))
    assert result == case["result"]


@pytest.mark.parametrize("case", PERIODS["spread_targets"], ids=lambda c: c["from"])
def test_spread_targets(case: dict[str, Any]) -> None:
    assert [p.value for p in spread_targets(PeriodType(case["from"]))] == case["to"]


# ── sharing ──────────────────────────────────────────────────────────────────────────────
SHARING = load("sharing.json")


@pytest.mark.parametrize("case", SHARING["split_cents"])
def test_split_cents(case: dict[str, Any]) -> None:
    result = split_cents(case["amount"], case["weights"])
    assert result == case["expected"]
    assert sum(result.values()) == case["amount"]


@pytest.mark.parametrize("case", SHARING["resolve_weights"])
def test_resolve_weights(case: dict[str, Any]) -> None:
    result = resolve_weights(case["shares"], case["default_split"], case["persons"])
    assert result == case["expected"]


# ── budget ───────────────────────────────────────────────────────────────────────────────
BUDGET = load("budget.json")


def operations_of(data: dict[str, Any]) -> list[Operation]:
    ops = []
    for o in data["operations"]:
        weights = resolve_weights(o.get("shares"), data["default_split"], data["persons"])
        ops.append(
            Operation(
                id=o["id"],
                day=dd(o["date"]),
                direction=Direction(o["direction"]),
                kind=Kind(o["kind"]),
                amount=o["amount"],
                shared=o["shared"],
                paid_by=o.get("paid_by"),
                allocations=tuple(
                    Allocation(a["line_id"], a["amount"]) for a in o.get("allocations", [])
                ),
                weights=weights,
                transfer_role=TransferRole(o["transfer_role"]) if o.get("transfer_role") else None,
                topup_line_id=o.get("topup_line_id"),
                topup_period=PeriodType(o["topup_period"]) if o.get("topup_period") else None,
                goal_id=o.get("goal_id"),
                joint=o.get("joint", False),
            )
        )
    return ops


OPS = operations_of(BUDGET)
LINES = [Line(x["id"], x["parent_id"]) for x in BUDGET["lines"]]
LIMITS = {
    x["id"]: Limit(
        id=x["id"],
        period=PeriodType(x["period"]),
        amount=x["amount"],
        line_id=x["line_id"],
        person_id=x["person_id"],
        starts_on=d(x.get("starts_on")),
        ends_on=d(x.get("ends_on")),
    )
    for x in BUDGET["limits"]
}


@pytest.mark.parametrize("case", BUDGET["consumption"])
def test_consumption(case: dict[str, Any]) -> None:
    window = Window(dd(case["start"]), dd(case["end"]))
    assert consumption(OPS, LINES, window, case["line_id"], case["person_id"]) == case["expected"]


@pytest.mark.parametrize(
    "case", BUDGET["limit_status"], ids=lambda c: f"{c['limit_id']}-{c['date']}"
)
def test_limit_status(case: dict[str, Any]) -> None:
    status = limit_status(
        LIMITS[case["limit_id"]],
        OPS,
        LINES,
        dd(case["date"]),
        dd(BUDGET["today"]),
        BUDGET["alert_threshold_pct"],
    )
    assert (status.window.start, status.window.end) == (dd(case["start"]), dd(case["end"]))
    assert status.consumed == case["consumed"]
    assert status.base_amount == case["base_amount"]
    assert status.topup == case["topup"]
    assert status.state.value == case["state"]
    assert status.projected == case["projected"]


# ── balance ──────────────────────────────────────────────────────────────────────────────
BALANCE = load("balance.json")


def test_balances() -> None:
    persons = BUDGET["persons"]
    assert balances(OPS, [], persons) == BALANCE["expected_without_settlements"]
    settlements = [Settlement(**s) for s in BALANCE["settlements"]]
    result = balances(OPS, settlements, persons)
    assert result == BALANCE["expected"]
    assert sum(result.values()) == 0
    assert [s.__dict__ for s in suggest_settlements(result)] == BALANCE["expected_suggestions"]


def test_balances_joint_account() -> None:
    ops = operations_of({**BUDGET, "operations": BALANCE["joint"]["operations"]})
    assert balances(ops, [], BUDGET["persons"]) == BALANCE["joint"]["expected"]


@pytest.mark.parametrize("case", BALANCE["suggestions"])
def test_suggest_settlements(case: dict[str, Any]) -> None:
    assert [s.__dict__ for s in suggest_settlements(case["balance"])] == case["expected"]


# ── solde des comptes ────────────────────────────────────────────────────────────────
ACCOUNT_BALANCE = load("account_balance.json")


@pytest.mark.parametrize("case", ACCOUNT_BALANCE["cases"], ids=lambda c: c["name"])
def test_account_balance(case: dict[str, Any]) -> None:
    movements = [
        Movement(dd(m["date"]), Direction(m["direction"]), m["amount"]) for m in case["movements"]
    ]
    result = account_balance(
        d(case["balance_date"]), case["balance_amount"], movements, dd(case["today"])
    )
    assert result == case["expected"]


# ── échéances à venir ────────────────────────────────────────────────────────────────
RECURRING = load("recurring.json")
PLANNED = RECURRING["planned"]
PLANNED_LINES = [Line(x["id"], x["parent_id"]) for x in PLANNED["lines"]]
DUES = [
    Planned(
        dd(x["date"]),
        x["line_id"],
        x["amount"],
        x["shared"],
        resolve_weights(None, PLANNED["default_split"], PLANNED["persons"]) if x["shared"] else {},
    )
    for x in PLANNED["dues"]
]


@pytest.mark.parametrize("case", RECURRING["pending"], ids=lambda c: c["_comment"])
def test_pending(case: dict[str, Any]) -> None:
    result = pending(
        dd(case["anchor"]),
        case["frequency"],
        d(case["until"]),
        [dd(x) for x in case["paid"]],
        Window(dd(case["start"]), dd(case["end"])),
        dd(case["today"]),
    )
    assert [x.isoformat() for x in result] == case["expected"]


@pytest.mark.parametrize("case", PLANNED["cases"], ids=lambda c: c["_comment"])
def test_planned(case: dict[str, Any]) -> None:
    window = Window(dd(case["start"]), dd(case["end"]))
    result = planned(DUES, PLANNED_LINES, window, case["line_id"], case["person_id"])
    assert result == case["expected"]


@pytest.mark.parametrize("case", PLANNED["limit_status"], ids=lambda c: c["_comment"])
def test_limit_status_planned(case: dict[str, Any]) -> None:
    x = case["limit"]
    lim = Limit(x["id"], PeriodType(x["period"]), x["amount"], x["line_id"], x["person_id"])
    st = limit_status(lim, [], PLANNED_LINES, dd(case["date"]), dd(case["today"]), 90, DUES)
    assert (st.consumed, st.planned, st.remaining) == (
        case["consumed"],
        case["planned"],
        case["remaining"],
    )
    assert st.remaining_after_planned == case["remaining_after_planned"]
    assert st.state.value == case["state"]


# ── goals ────────────────────────────────────────────────────────────────────────────────
GOALS = load("goals.json")


@pytest.mark.parametrize("case", GOALS["cases"])
def test_goal_progress(case: dict[str, Any]) -> None:
    p = goal_progress(case["target"], d(case["deadline"]), case["contributions"], dd(case["today"]))
    assert (p.saved, p.remaining, p.reached) == (case["saved"], case["remaining"], case["reached"])
    assert (p.months_left, p.monthly_pace, p.overdue) == (
        case["months_left"],
        case["monthly_pace"],
        case["overdue"],
    )


# ── labels ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("case", load("normalize.json")["cases"], ids=lambda c: c["input"])
def test_normalize_label(case: dict[str, Any]) -> None:
    assert normalize_label(case["input"]) == case["expected"]
