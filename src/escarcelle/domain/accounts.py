"""Solde des comptes par recalage (docs/superpowers/specs/2026-12-13-solde-des-comptes-design.md).

Le recalage fixe le solde donné par la banque à une date ; le solde courant y ajoute les
mouvements du compte datés après cette date (le solde « au JJ/MM » inclut déjà ce jour-là) et
au plus tard aujourd'hui.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from escarcelle.domain.budget import Direction


@dataclass(frozen=True)
class Movement:
    """Mouvement d'un compte : une opération non supprimée, réduite à son effet sur le solde."""

    day: date
    direction: Direction
    amount: int


def account_balance(
    balance_date: date | None,
    balance_amount: int | None,
    movements: Iterable[Movement],
    today: date,
) -> int | None:
    """Solde au jour `today`, ou None si le compte n'a pas été recalé."""
    if balance_date is None or balance_amount is None:
        return None
    total = balance_amount
    for m in movements:
        if balance_date < m.day <= today:
            total += m.amount if m.direction is Direction.IN else -m.amount
    return total
