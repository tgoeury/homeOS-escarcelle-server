"""Exécute les vecteurs de test communs au serveur et à l'app Android (ADR-012)."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from escarcelle.domain.balance import Settlement, balances, suggest_settlements
from escarcelle.domain.budget import (
    Allocation,
    Direction,
    Kind,
    Limit,
    Line,
    Operation,
    TransferRole,
    consumption,
    limit_status,
)
from escarcelle.domain.goals import goal_progress
from escarcelle.domain.labels import normalize_label
from escarcelle.domain.money import AmountError, format_amount, parse_amount
from escarcelle.domain.periods import (
    PeriodType,
    Window,
    div_round,
    elapsed_days,
    shift,
    window_for,
)
from escarcelle.domain.sharing import resolve_weights, split_cents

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


@pytest.mark.parametrize("case", BALANCE["suggestions"])
def test_suggest_settlements(case: dict[str, Any]) -> None:
    assert [s.__dict__ for s in suggest_settlements(case["balance"])] == case["expected"]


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
