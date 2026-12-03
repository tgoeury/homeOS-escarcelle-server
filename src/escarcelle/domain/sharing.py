"""Quotes-parts des opérations partagées (50/50 ou ratio personnalisé)."""

from collections.abc import Iterable, Mapping


def resolve_weights(
    operation_shares: Mapping[str, int] | None,
    default_split: Mapping[str, int] | None,
    active_persons: Iterable[str],
) -> dict[str, int]:
    """Poids applicables à une opération partagée.

    Priorité : ratio propre à l'opération, puis règle du foyer, puis parts égales entre les
    personnes actives. Une règle du foyer qui ne couvre pas toutes les personnes actives
    (personne ajoutée depuis) est ignorée au profit des parts égales.
    """
    persons = sorted(set(active_persons))
    if operation_shares and any(w > 0 for w in operation_shares.values()):
        return {p: w for p, w in operation_shares.items() if w > 0}
    if default_split and set(persons) <= {p for p, w in default_split.items() if w > 0}:
        return {p: w for p, w in default_split.items() if w > 0}
    return dict.fromkeys(persons, 1)


def split_cents(amount: int, weights: Mapping[str, int]) -> dict[str, int]:
    """Répartit `amount` centimes selon `weights`, au centime près, sans perte ni création.

    Méthode du plus fort reste ; à reste égal, l'ordre alphabétique des identifiants
    départage, pour un résultat identique sur le serveur et sur le téléphone.
    """
    positive = {k: w for k, w in weights.items() if w > 0}
    if not positive:
        raise ValueError("aucun poids positif")
    total = sum(positive.values())
    sign = -1 if amount < 0 else 1
    base = abs(amount)
    shares = {k: base * w // total for k, w in positive.items()}
    remainders = sorted(positive, key=lambda k: (-(base * positive[k] % total), k))
    for k in remainders[: base - sum(shares.values())]:
        shares[k] += 1
    return {k: sign * v for k, v in shares.items()}
