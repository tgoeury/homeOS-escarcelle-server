"""Équilibre entre personnes sur les opérations partagées (A-10)."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from escarcelle.domain.budget import Kind, Operation
from escarcelle.domain.sharing import split_cents


@dataclass(frozen=True)
class Settlement:
    """`from_person` a remboursé `amount` à `to_person`."""

    from_person: str
    to_person: str
    amount: int


def balances(
    operations: Iterable[Operation], settlements: Iterable[Settlement], persons: Sequence[str]
) -> dict[str, int]:
    """Solde de chacun : positif = les autres lui doivent, négatif = il doit. Somme nulle.

    Dépense partagée : celui qui paie avance le total, chacun doit sa quote-part.
    Remboursement partagé : celui qui l'encaisse doit le total, chacun récupère sa part.
    Opération d'un compte joint en mode « compte joint » : payée par le pot commun, elle
    n'entre pas dans l'équilibre (ADR-045).
    """
    result = dict.fromkeys(persons, 0)
    for op in operations:
        if not op.shared or op.joint or op.paid_by is None or not op.weights:
            continue
        if op.kind is Kind.EXPENSE:
            sign = 1
        elif op.kind is Kind.REFUND:
            sign = -1
        else:
            continue
        result[op.paid_by] = result.get(op.paid_by, 0) + sign * op.amount
        for person, share in split_cents(op.amount, op.weights).items():
            result[person] = result.get(person, 0) - sign * share
    for s in settlements:
        result[s.from_person] = result.get(s.from_person, 0) + s.amount
        result[s.to_person] = result.get(s.to_person, 0) - s.amount
    return result


def suggest_settlements(balance: dict[str, int]) -> list[Settlement]:
    """Remboursements qui soldent les comptes, en un minimum de virements (glouton)."""
    debtors = sorted((p for p, v in balance.items() if v < 0), key=lambda p: (balance[p], p))
    creditors = sorted((p for p, v in balance.items() if v > 0), key=lambda p: (-balance[p], p))
    owes = {p: -balance[p] for p in debtors}
    due = {p: balance[p] for p in creditors}
    out: list[Settlement] = []
    i = j = 0
    while i < len(debtors) and j < len(creditors):
        debtor, creditor = debtors[i], creditors[j]
        amount = min(owes[debtor], due[creditor])
        out.append(Settlement(debtor, creditor, amount))
        owes[debtor] -= amount
        due[creditor] -= amount
        if owes[debtor] == 0:
            i += 1
        if due[creditor] == 0:
            j += 1
    return out
