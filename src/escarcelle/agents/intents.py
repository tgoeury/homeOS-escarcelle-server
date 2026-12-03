"""Exécution des intentions des agents (ADR-013).

Chaque intention renvoie un résultat structuré (pour l'agent) et une phrase (pour l'humain,
dans la langue du message). Une demande incomplète ou ambiguë renvoie
`needs_clarification` avec la question et les choix possibles, sans rien écrire.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.agents.nlp import fold
from escarcelle.db.base import uuid7
from escarcelle.db.models import Account, BudgetLine, Goal, MerchantRule, Person
from escarcelle.domain.labels import normalize_label
from escarcelle.domain.money import AmountError, format_amount, parse_amount
from escarcelle.domain.periods import PeriodType, window_for
from escarcelle.entities import BY_NAME, DomainError, apply
from escarcelle.services import calc
from escarcelle.services import recurring as rec

# Mots courants → ligne de budget par défaut (clé `seed_key`).
SYNONYMS = {
    "courses": "groceries",
    "supermarche": "groceries",
    "groceries": "groceries",
    "alimentation": "food",
    "food": "food",
    "resto": "restaurants",
    "restaurant": "restaurants",
    "restaurants": "restaurants",
    "eating out": "restaurants",
    "essence": "fuel",
    "carburant": "fuel",
    "fuel": "fuel",
    "gas": "fuel",
    "train": "public_transport",
    "metro": "public_transport",
    "bus": "public_transport",
    "transport": "transport",
    "loyer": "housing",
    "rent": "housing",
    "logement": "housing",
    "electricite": "energy",
    "edf": "energy",
    "gaz": "energy",
    "eau": "energy",
    "energie": "energy",
    "energy": "energy",
    "pharmacie": "health",
    "medecin": "health",
    "sante": "health",
    "health": "health",
    "doctor": "health",
    "veto": "vet",
    "veterinaire": "vet",
    "vet": "vet",
    "croquettes": "pet_food",
    "animaux": "pets",
    "pets": "pets",
    "cinema": "leisure",
    "sortie": "leisure",
    "loisirs": "leisure",
    "vetements": "shopping",
    "shopping": "shopping",
    "abonnement": "subscriptions",
    "netflix": "subscriptions",
    "cadeau": "gifts",
    "gift": "gifts",
    "bricolage": "home_care",
}


class Clarify(Exception):
    def __init__(self, question: str, options: list[str] | None = None) -> None:
        super().__init__(question)
        self.question = question
        self.options = options or []


@dataclass
class Outcome:
    status: str  # done | needs_clarification | error
    result: dict[str, Any] = field(default_factory=dict)
    text: str = ""


class Context:
    def __init__(self, session: Session, locale: str, source: str, today: date) -> None:
        self.session = session
        self.locale = "en" if locale.startswith("en") else "fr"
        self.source = source
        self.today = today
        self.household = calc.household(session)
        self.persons = list(
            session.scalars(select(Person).where(Person.deleted_at.is_(None), Person.active))
        )
        self.lines = list(
            session.scalars(
                select(BudgetLine).where(
                    BudgetLine.deleted_at.is_(None), BudgetLine.archived.is_(False)
                )
            )
        )

    def t(self, fr: str, en: str) -> str:
        return en if self.locale == "en" else fr

    def money(self, cents: int) -> str:
        return format_amount(cents, self.locale, self.household.currency)

    # ── Résolution des références ──
    def person(self, ref: str | None) -> Person | None:
        if not ref:
            return None
        key = fold(ref)
        found = [
            p
            for p in self.persons
            if p.id == ref or fold(p.name) == key or fold(p.name).startswith(key)
        ]
        if len(found) != 1:
            raise Clarify(self.t("Qui a payé ?", "Who paid?"), [p.name for p in self.persons])
        return found[0]

    def line(
        self, ref: str | None, kind: str = "expense", text: str | None = None
    ) -> BudgetLine | None:
        candidates = [x for x in self.lines if x.kind == kind]
        if ref:
            key = fold(ref)
            exact = [
                x for x in candidates if x.id == ref or x.seed_key == ref or fold(x.name) == key
            ]
            if exact:
                return exact[0]
            partial = [x for x in candidates if key in fold(x.name) or fold(x.name) in key]
            if len(partial) == 1:
                return partial[0]
        haystack = fold(" ".join(x for x in (ref, text) if x))
        for word, seed in SYNONYMS.items():
            if word in haystack.split() or f" {word} " in f" {haystack} ":
                match = next((x for x in candidates if x.seed_key == seed), None)
                if match:
                    return match
        named = [x for x in candidates if fold(x.name) in haystack]
        if named:
            return max(named, key=lambda x: len(x.name))
        return None

    def rule_line(self, origin: str | None) -> BudgetLine | None:
        if not origin:
            return None
        key = normalize_label(origin)
        rules = self.session.scalars(
            select(MerchantRule).where(MerchantRule.deleted_at.is_(None))
        ).all()
        best = max(
            (r for r in rules if r.pattern in key or key in r.pattern),
            key=lambda r: r.hits,
            default=None,
        )
        return self.session.get(BudgetLine, best.budget_line_id) if best else None

    def goal(self, ref: str | None) -> Goal:
        goals = list(
            self.session.scalars(
                select(Goal).where(Goal.deleted_at.is_(None), Goal.archived.is_(False))
            )
        )
        if ref:
            key = fold(ref)
            found = [g for g in goals if g.id == ref or key in fold(g.name) or fold(g.name) in key]
            if len(found) == 1:
                return found[0]
        raise Clarify(self.t("Quel objectif ?", "Which goal?"), [g.name for g in goals])


def _amount(value: Any) -> int:
    """Montant d'un agent : chaîne décimale (« 23,40 »), nombre en euros, ou `amount_cents`."""
    if isinstance(value, bool) or value is None:
        raise AmountError("montant manquant")
    if isinstance(value, int | float):
        return round(value * 100)
    return parse_amount(str(value))


def _date(value: Any, today: date) -> date:
    if value in (None, "", "today", "aujourd'hui"):
        return today
    if isinstance(value, date):
        return value
    if value in ("yesterday", "hier"):
        return today - timedelta(days=1)
    return date.fromisoformat(str(value))


def operation_create(ctx: Context, p: dict[str, Any]) -> Outcome:
    try:
        cents = int(p["amount_cents"]) if "amount_cents" in p else _amount(p.get("amount"))
    except (AmountError, ValueError) as exc:
        raise Clarify(ctx.t("Quel montant ?", "What amount?")) from exc
    if cents <= 0:
        raise Clarify(ctx.t("Quel montant ?", "What amount?"))
    kind = p.get("kind", "expense")
    line_kind = "income" if kind == "income" else "expense"
    line = ctx.line(p.get("line"), line_kind, p.get("text")) or ctx.rule_line(p.get("origin"))
    if line is None and kind in ("expense", "refund"):
        tops = [x.name for x in ctx.lines if x.kind == "expense" and x.parent_id is None]
        raise Clarify(ctx.t("Sur quelle ligne de budget ?", "Which budget line?"), tops)
    payer = ctx.person(p.get("person")) if p.get("person") else None
    account = None
    if p.get("account"):
        key = fold(str(p["account"]))
        account = next(
            (
                a
                for a in ctx.session.scalars(select(Account).where(Account.deleted_at.is_(None)))
                if a.id == p["account"] or fold(a.name) == key
            ),
            None,
        )
    day = _date(p.get("date"), ctx.today)
    data = {
        "date": day.isoformat(),
        "direction": "out" if kind == "expense" else "in",
        "kind": kind,
        "amount": cents,
        "origin": (p.get("origin") or None) and str(p["origin"]).strip()[:120],
        "note": p.get("note"),
        "paid_by": payer.id if payer else None,
        "account_id": account.id if account else None,
        "shared": bool(p.get("shared", True)),
        "source": "agent",
        "allocations": [{"budget_line_id": line.id, "amount": cents}] if line else [],
    }
    spec = BY_NAME["operation"]
    op = apply(
        ctx.session,
        spec,
        None,
        uuid7(),
        spec.schema.model_validate(data),
        device_id=f"agent:{ctx.source}"[:36],
        person_id=payer.id if payer else None,
    )
    ctx.session.flush()
    where = f" ({line.name})" if line else ""
    who = f" · {payer.name}" if payer else ""
    return Outcome(
        "done",
        {
            "operation_id": op.id,
            "amount": cents,
            "budget_line_id": line.id if line else None,
            "date": day.isoformat(),
        },
        ctx.t(
            f"Noté : {ctx.money(cents)}{where} le {day:%d/%m}{who}.",
            f"Saved: {ctx.money(cents)}{where} on {day:%m/%d}{who}.",
        ),
    )


def budget_status(ctx: Context, p: dict[str, Any]) -> Outcome:
    line = ctx.line(p.get("line")) if p.get("line") else None
    if p.get("line") and line is None:
        raise Clarify(
            ctx.t("Quelle ligne de budget ?", "Which budget line?"),
            [x.name for x in ctx.lines if x.parent_id is None and x.kind == "expense"],
        )
    statuses = calc.budget_status(ctx.session, ctx.today, ctx.today)
    period = p.get("period", "month")
    rows = [
        s
        for s in statuses
        if s["person_id"] is None
        and s["period"] == period
        and s["budget_line_id"] == (line.id if line else None)
    ]
    if not rows and line is None:
        rows = [s for s in statuses if s["person_id"] is None and s["period"] == period]
    if not rows:
        window = window_for(PeriodType(period), ctx.today)
        spent = calc.consumption_report(ctx.session, window.start, window.end)
        consumed = next(
            (x["consumed"] for x in spent["lines"] if line and x["budget_line_id"] == line.id),
            spent["total"],
        )
        return Outcome(
            "done",
            {"consumed": consumed, "limit": None},
            ctx.t(
                f"Dépensé : {ctx.money(consumed)} (aucune limite définie).",
                f"Spent: {ctx.money(consumed)} (no limit set).",
            ),
        )
    s = rows[0]
    name = line.name if line else ctx.t("budget global", "overall budget")
    if s["state"] == "exceeded":
        text = ctx.t(
            f"{name} : dépassé de {ctx.money(-s['remaining'])} ({ctx.money(s['consumed'])} sur {ctx.money(s['amount'])}).",
            f"{name}: over by {ctx.money(-s['remaining'])} ({ctx.money(s['consumed'])} of {ctx.money(s['amount'])}).",
        )
    else:
        text = ctx.t(
            f"{name} : il reste {ctx.money(s['remaining'])} sur {ctx.money(s['amount'])}.",
            f"{name}: {ctx.money(s['remaining'])} left of {ctx.money(s['amount'])}.",
        )
    return Outcome("done", {"limits": rows}, text)


def balance_get(ctx: Context, p: dict[str, Any]) -> Outcome:
    report = calc.balance_report(ctx.session)
    names = {x.id: x.name for x in ctx.persons}
    parts = [
        ctx.t(
            f"{names.get(s['from_person'], '?')} doit {ctx.money(s['amount'])} à {names.get(s['to_person'], '?')}",
            f"{names.get(s['from_person'], '?')} owes {names.get(s['to_person'], '?')} {ctx.money(s['amount'])}",
        )
        for s in report["suggestions"]
    ]
    return Outcome(
        "done",
        report,
        "; ".join(parts) + "." if parts else ctx.t("Vous êtes quittes.", "You're all square."),
    )


def goal_status(ctx: Context, p: dict[str, Any]) -> Outcome:
    goal = ctx.goal(p.get("goal"))
    g = next(x for x in calc.goals_report(ctx.session, ctx.today) if x["goal_id"] == goal.id)
    pace = (
        f" · {ctx.money(g['monthly_pace'])}/{ctx.t('mois', 'month')}" if g["monthly_pace"] else ""
    )
    return Outcome(
        "done",
        g,
        ctx.t(
            f"{goal.name} : {ctx.money(g['saved'])} sur {ctx.money(g['target'])}{pace}.",
            f"{goal.name}: {ctx.money(g['saved'])} of {ctx.money(g['target'])}{pace}.",
        ),
    )


def goal_contribute(ctx: Context, p: dict[str, Any]) -> Outcome:
    goal = ctx.goal(p.get("goal"))
    try:
        cents = int(p["amount_cents"]) if "amount_cents" in p else _amount(p.get("amount"))
    except (AmountError, ValueError) as exc:
        raise Clarify(ctx.t("Quel montant ?", "What amount?")) from exc
    payer = ctx.person(p.get("person")) if p.get("person") else None
    spec = BY_NAME["goal_entry"]
    data = {
        "goal_id": goal.id,
        "date": ctx.today.isoformat(),
        "amount": cents,
        "person_id": payer.id if payer else None,
        "note": p.get("note"),
    }
    apply(
        ctx.session,
        spec,
        None,
        uuid7(),
        spec.schema.model_validate(data),
        device_id=f"agent:{ctx.source}"[:36],
    )
    ctx.session.flush()
    return Outcome(
        "done",
        {"goal_id": goal.id, "amount": cents},
        ctx.t(
            f"{ctx.money(abs(cents))} {'ajoutés à' if cents > 0 else 'retirés de'} « {goal.name} ».",
            f"{ctx.money(abs(cents))} {'added to' if cents > 0 else 'taken from'} “{goal.name}”.",
        ),
    )


def recurring_upcoming(ctx: Context, p: dict[str, Any]) -> Outcome:
    horizon = ctx.today + timedelta(days=int(p.get("days", 30)))
    dues = [
        d for d in rec.dues(ctx.session, ctx.today) if not d.paid and d.due and d.due <= horizon
    ]
    items = [
        {
            "recurring_id": d.recurring.id,
            "name": d.recurring.name,
            "due": d.due.isoformat() if d.due else None,
            "amount": d.recurring.amount,
        }
        for d in dues
    ]
    text = ", ".join(
        f"{d.recurring.name} {ctx.money(d.recurring.amount)} ({d.due:%d/%m})" for d in dues if d.due
    )
    return Outcome(
        "done", {"upcoming": items}, text or ctx.t("Aucune échéance à venir.", "No upcoming bill.")
    )


def insights_summary(ctx: Context, p: dict[str, Any]) -> Outcome:
    period = PeriodType(p.get("period", "month"))
    report = calc.insights(ctx.session, period, ctx.today)
    names = {x.id: x.name for x in ctx.lines}
    top = sorted(report["by_line"], key=lambda x: -x["consumed"])[:3]
    tops = ", ".join(
        f"{names.get(x['budget_line_id'], '?')} {ctx.money(x['consumed'])}"
        for x in top
        if x["consumed"] > 0
    )
    return Outcome(
        "done",
        report,
        ctx.t(
            f"Dépenses nettes : {ctx.money(report['net_spent'])}. Principaux postes : {tops or '—'}.",
            f"Net spending: {ctx.money(report['net_spent'])}. Top lines: {tops or '—'}.",
        ),
    )


HANDLERS = {
    "operation.create": operation_create,
    "budget.status": budget_status,
    "balance.get": balance_get,
    "goal.status": goal_status,
    "goal.contribute": goal_contribute,
    "recurring.upcoming": recurring_upcoming,
    "insights.summary": insights_summary,
}


def run(ctx: Context, intent: str, params: dict[str, Any]) -> Outcome:
    handler = HANDLERS.get(intent)
    if handler is None:
        return Outcome(
            "needs_clarification",
            {
                "question": ctx.t("Je n'ai pas compris la demande.", "I didn't understand."),
                "intents": list(HANDLERS),
            },
            ctx.t("Je n'ai pas compris la demande.", "I didn't understand."),
        )
    try:
        return handler(ctx, params)
    except Clarify as c:
        return Outcome(
            "needs_clarification", {"question": c.question, "options": c.options}, c.question
        )
    except (DomainError, ValueError) as exc:
        return Outcome("error", {"error": str(exc)}, str(exc))
