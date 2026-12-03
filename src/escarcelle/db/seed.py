"""Données créées au premier démarrage : paramètres du foyer et lignes de budget par défaut."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.db.base import uuid7
from escarcelle.db.models import HOUSEHOLD_ID, BudgetLine, Household
from escarcelle.i18n import translate

# (clé, icône Phosphor, sous-lignes) — specifications.md § 5, ADR-030.
DEFAULT_EXPENSE_LINES: list[tuple[str, str, list[tuple[str, str]]]] = [
    ("housing", "ph-house", []),
    ("energy", "ph-lightning", []),
    ("food", "ph-basket", [("groceries", "ph-shopping-cart"), ("restaurants", "ph-fork-knife")]),
    ("transport", "ph-car", [("fuel", "ph-gas-pump"), ("public_transport", "ph-train")]),
    ("health", "ph-first-aid-kit", []),
    ("pets", "ph-paw-print", [("vet", "ph-stethoscope"), ("pet_food", "ph-bone")]),
    ("leisure", "ph-ticket", []),
    ("shopping", "ph-bag", []),
    ("subscriptions", "ph-repeat", []),
    ("home_care", "ph-wrench", []),
    ("gifts", "ph-gift", []),
    ("misc", "ph-dots-three", []),
]
DEFAULT_INCOME_LINES: list[tuple[str, str]] = [
    ("salaries", "ph-briefcase"),
    ("other_income", "ph-coins"),
]


def seed(session: Session, locale: str = "fr") -> bool:
    """Crée le foyer et les lignes par défaut si la base est vierge. Renvoie True si créé."""
    if session.get(Household, HOUSEHOLD_ID) is not None:
        return False
    session.add(Household(id=HOUSEHOLD_ID, locale=locale, default_split={}))
    if session.scalar(select(BudgetLine.id).limit(1)) is not None:
        return True
    position = 0
    for key, icon, children in DEFAULT_EXPENSE_LINES:
        parent = BudgetLine(
            id=uuid7(),
            name=translate(f"line.{key}", locale),
            kind="expense",
            icon=icon,
            position=position,
            seed_key=key,
        )
        session.add(parent)
        position += 1
        for child_key, child_icon in children:
            session.add(
                BudgetLine(
                    id=uuid7(),
                    name=translate(f"line.{child_key}", locale),
                    kind="expense",
                    parent_id=parent.id,
                    icon=child_icon,
                    position=position,
                    seed_key=child_key,
                )
            )
            position += 1
    for key, icon in DEFAULT_INCOME_LINES:
        session.add(
            BudgetLine(
                id=uuid7(),
                name=translate(f"line.{key}", locale),
                kind="income",
                icon=icon,
                position=position,
                seed_key=key,
            )
        )
        position += 1
    return True
