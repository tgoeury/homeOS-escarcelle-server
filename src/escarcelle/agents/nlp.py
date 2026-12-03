"""Analyseur de secours par règles (S-07) : quand les agents IA sont indisponibles, le serveur
comprend lui-même des phrases simples, en français et en anglais.

    « 23,40 € chez Carrefour, courses »          → operation.create
    « hier 12 € resto payé par Sam »             → operation.create
    « combien reste-t-il pour les courses ? »    → budget.status
    « ajoute 50 € à l'objectif vacances »        → goal.contribute
    « qui doit combien ? » / « who owes whom »   → balance.get

L'analyse produit une intention et ses paramètres bruts ; leur résolution (ligne, personne,
objectif) et les demandes de précision se font dans `intents`.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from escarcelle.domain.money import AmountError, parse_amount


def fold(text: str) -> str:
    t = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


_AMOUNT = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(€|eur\b|euros?\b)?",
    re.I,
)
_MONTHS = {
    "janvier": 1,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "decembre": 12,
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


@dataclass
class Parsed:
    intent: str
    params: dict[str, Any] = field(default_factory=dict)


def amounts(text: str) -> list[tuple[int, bool]]:
    """(centimes, explicitement monétaire) pour chaque nombre du texte."""
    out = []
    for m in _AMOUNT.finditer(text):
        whole = re.sub(r"[ \u00a0\u202f]", "", m.group(1))
        try:
            cents = parse_amount(f"{whole},{m.group(2)}" if m.group(2) else whole)
        except AmountError:
            continue
        out.append((cents, bool(m.group(3))))
    return out


def find_date(text: str, today: date) -> date | None:
    t = fold(text)
    if re.search(r"\bavant[- ]hier\b|\bday before yesterday\b", t):
        return today - timedelta(days=2)
    if re.search(r"\bhier\b|\byesterday\b", t):
        return today - timedelta(days=1)
    if re.search(r"\baujourd'?hui\b|\btoday\b", t):
        return today
    if m := re.search(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?\b", t):
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        year = today.year if y is None else (2000 + int(y) if len(y) == 2 else int(y))
        try:
            return date(year, mo, d)
        except ValueError:
            return None
    if m := re.search(r"\b(?:le\s+)?(\d{1,2})\s+(" + "|".join(_MONTHS) + r")\b", t):
        try:
            return date(today.year, _MONTHS[m.group(2)], int(m.group(1)))
        except ValueError:
            return None
    return None


def _merchant(text: str) -> str | None:
    m = re.search(
        r"\b(?:chez|at|from|a|au|aux)\s+([^,.;!?\d€]+?)(?=\s*(?:,|\.|;|!|\?|$|\bpour\b|\bfor\b|\bpaye|\bpaid|\bhier\b|\baujourd|\byesterday|\btoday|\ble\s+\d))",
        text,
        re.I,
    )
    if not m:
        return None
    name = m.group(1).strip(" '\"")
    return name if 2 <= len(name) <= 60 else None


def _person(text: str) -> str | None:
    if m := re.search(
        r"\b(?:paye|payee|payé|payée|regle|réglé)\s+par\s+([\w-]+)|\bpaid\s+by\s+([\w-]+)|\bpar\s+([\w-]+)\b|\b([\w-]+)\s+(?:a\s+paye|a\s+payé|paid)\b",
        text,
        re.I,
    ):
        return next(g for g in m.groups() if g)
    return None


def parse(text: str, today: date) -> Parsed:
    t = fold(text)
    found = amounts(text)
    money = [c for c, explicit in found if explicit] or [c for c, _ in found]
    if re.search(r"\bqui doit\b|\bequilibre\b|\bquittes?\b|\bwho owes\b|\bbalance\b|\bsettle", t):
        return Parsed("balance.get")
    if (
        re.search(
            r"\bfactures?\b|\bechean|\babonnements?\b|\bbills?\b|\bupcoming\b|\bsubscriptions?\b", t
        )
        and not money
    ):
        return Parsed("recurring.upcoming")
    if re.search(
        r"\bresume\b|\bbilan\b|\bsummary\b|\boverview\b|\bcombien (?:avons|a-t-on|on a|avez)[- ]", t
    ):
        return Parsed(
            "insights.summary",
            {"period": "year" if re.search(r"\bannee\b|\byear\b", t) else "month"},
        )
    goal = re.search(
        r"\b(?:objectif|cagnotte|goal|epargne pour)\s+(?:de\s+|d'|des\s+|du\s+|pour\s+|for\s+)?([\w' -]+?)(?=\s*(?:,|\.|\?|!|$|\bde\b|\bavec\b))",
        t,
    )
    if (
        goal
        and money
        and re.search(
            r"\bajout|\bverse|\bmet[s]?\b|\bmettre\b|\badd|\bput|\bsave|\bretir|\bwithdraw", t
        )
    ):
        sign = -1 if re.search(r"\bretir|\bwithdraw|\benlev", t) else 1
        return Parsed(
            "goal.contribute",
            {
                "goal": goal.group(1).strip(),
                "amount_cents": sign * money[0],
                "person": _person(text),
            },
        )
    if goal and not money:
        return Parsed("goal.status", {"goal": goal.group(1).strip()})
    if not money and re.search(
        r"\breste|\bcombien|\bbudget|\bleft\b|\bremaining|\bdepense|\bspent", t
    ):
        line = re.search(
            r"\b(?:pour|en|sur|for|on|in)\s+(?:les?\s+|la\s+|l'|the\s+)?([\w' -]+?)(?=\s*(?:\?|,|\.|$|\bcette\b|\bce\b|\bthis\b))",
            t,
        )
        period = (
            "week"
            if re.search(r"\bsemaine\b|\bweek\b", t)
            else "year"
            if re.search(r"\bannee\b|\byear\b", t)
            else "month"
        )
        return Parsed(
            "budget.status", {"line": line.group(1).strip() if line else None, "period": period}
        )
    if money:
        kind = (
            "refund"
            if re.search(r"\brembours|\brefund", t)
            else "income"
            if re.search(r"\bsalaire|\brevenu|\bincome|\bpaie\b|\bsalary", t)
            else "expense"
        )
        return Parsed(
            "operation.create",
            {
                "amount_cents": money[0],
                "kind": kind,
                "date": find_date(text, today),
                "origin": _merchant(text),
                "person": _person(text),
                "shared": not re.search(r"\bperso(?:nnel(?:le)?)?\b|\bpersonal\b", t),
                "text": text,
            },
        )
    return Parsed("unknown")
