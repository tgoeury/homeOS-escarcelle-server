"""Registre des objets synchronisés : schéma, table, chemin REST, ordre d'application.

Le format d'échange d'un objet est le même pour l'API REST et pour la synchro :

    {"id": "...", "data": {champs modifiables}, "meta": {révision, horodatages, lecture seule}}
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.api.schemas import (
    AccountData,
    AttachmentData,
    BudgetLimitData,
    BudgetLineData,
    Data,
    GoalData,
    GoalEntryData,
    HouseholdData,
    MerchantRuleData,
    OperationData,
    PersonData,
    RecurringData,
    SettlementData,
)
from escarcelle.db.base import Synced, utcnow
from escarcelle.db.models import (
    Account,
    Attachment,
    BudgetLimit,
    BudgetLine,
    Goal,
    GoalEntry,
    Household,
    MerchantRule,
    Operation,
    OperationAllocation,
    OperationShare,
    Person,
    Recurring,
    Settlement,
)
from escarcelle.domain.budget import Kind
from escarcelle.services.recurring import payment_in_window


class DomainError(ValueError):
    """Donnée valide en soi mais incohérente avec la base (référence absente, mauvais type…)."""


class DuplicatePayment(DomainError):
    """Seconde opération liée à une facture dans une période déjà payée (ADR-050)."""

    def __init__(self, existing: Operation) -> None:
        super().__init__(
            f"échéance « {existing.origin or ''} » déjà payée le {existing.day:%d/%m/%Y}"
        )
        self.existing = existing


@dataclass(frozen=True)
class EntitySpec:
    name: str  # nom dans la synchro
    path: str  # chemin REST sous /api/v1
    model: type[Synced]
    schema: type[Data]
    readonly: tuple[str, ...] = ()  # champs calculés par le serveur, renvoyés dans meta
    # Champs conservés quand une écriture ne les mentionne pas (téléphone d'une version
    # antérieure à leur ajout) ; une valeur nulle explicite les efface.
    keep_if_absent: tuple[str, ...] = ()


# Ordre = ordre d'application d'un lot de synchro (les références d'abord).
ENTITIES: tuple[EntitySpec, ...] = (
    EntitySpec("household", "household", Household, HouseholdData),
    EntitySpec("person", "persons", Person, PersonData, keep_if_absent=("homeos_profile_id",)),
    EntitySpec(
        "account",
        "accounts",
        Account,
        AccountData,
        keep_if_absent=("balance_date", "balance_amount"),
    ),
    EntitySpec("budget_line", "budget-lines", BudgetLine, BudgetLineData),
    EntitySpec("budget_limit", "budget-limits", BudgetLimit, BudgetLimitData),
    EntitySpec("goal", "goals", Goal, GoalData),
    EntitySpec("recurring", "recurring", Recurring, RecurringData),
    EntitySpec("operation", "operations", Operation, OperationData),
    EntitySpec("goal_entry", "goal-entries", GoalEntry, GoalEntryData),
    EntitySpec("settlement", "settlements", Settlement, SettlementData),
    EntitySpec(
        "attachment", "attachments", Attachment, AttachmentData, ("size", "sha256", "has_file")
    ),
    EntitySpec("merchant_rule", "merchant-rules", MerchantRule, MerchantRuleData),
)
BY_NAME = {spec.name: spec for spec in ENTITIES}
ORDER = {spec.name: i for i, spec in enumerate(ENTITIES)}


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def envelope(spec: EntitySpec, obj: Synced) -> dict[str, Any]:
    data = spec.schema.model_validate(obj).model_dump(mode="json", by_alias=True)
    meta: dict[str, Any] = {
        "revision": obj.revision,
        "created_at": iso(obj.created_at),
        "updated_at": iso(obj.updated_at),
        "updated_by": obj.updated_by,
        "device_id": obj.device_id,
        "deleted_at": iso(obj.deleted_at),
    }
    for field in spec.readonly:
        meta[field] = getattr(obj, field)
    return {"id": obj.id, "data": data, "meta": meta}


def _get_live(session: Session, model: type[Synced], obj_id: str | None) -> Any:
    if obj_id is None:
        return None
    obj = session.get(model, obj_id)
    return None if obj is None or obj.deleted_at is not None else obj


def _need(session: Session, model: type[Synced], obj_id: str | None, label: str) -> Any:
    obj = _get_live(session, model, obj_id)
    if obj_id is not None and obj is None:
        raise DomainError(f"{label} {obj_id} introuvable")
    return obj


def check_references(session: Session, spec: EntitySpec, obj_id: str, data: Data) -> None:
    """Vérifications qui demandent la base ; lève DomainError."""
    if isinstance(data, BudgetLineData) and data.parent_id is not None:
        parent = _need(session, BudgetLine, data.parent_id, "ligne parente")
        if parent.id == obj_id:
            raise DomainError("une ligne ne peut pas être sa propre parente")
        if parent.parent_id is not None:
            raise DomainError("un seul niveau de sous-lignes (ADR-018)")
        if parent.kind != data.kind:
            raise DomainError("une sous-ligne a le même type que sa ligne parente")
        has_children = session.scalar(
            select(BudgetLine.id)
            .where(BudgetLine.parent_id == obj_id, BudgetLine.deleted_at.is_(None))
            .limit(1)
        )
        if has_children:
            raise DomainError("une ligne qui a des sous-lignes ne peut pas devenir sous-ligne")
    elif isinstance(data, PersonData) and data.homeos_profile_id is not None:
        other = session.scalar(
            select(Person).where(
                Person.homeos_profile_id == data.homeos_profile_id,
                Person.deleted_at.is_(None),
                Person.id != obj_id,
            )
        )
        if other is not None:
            raise DomainError(
                f"profil homeOS « {data.homeos_profile_id} » déjà lié à « {other.name} »"
            )
    elif isinstance(data, BudgetLimitData):
        line = _need(session, BudgetLine, data.budget_line_id, "ligne de budget")
        if line is not None and line.kind != "expense":
            raise DomainError("une limite porte sur une ligne de dépenses")
        _need(session, Person, data.person_id, "personne")
    elif isinstance(data, OperationData):
        expected_kind = "income" if data.kind is Kind.INCOME else "expense"
        for alloc in data.allocations:
            line = _need(session, BudgetLine, alloc.budget_line_id, "ligne de budget")
            if line.kind != expected_kind:
                raise DomainError(
                    f"la ligne « {line.name} » n'est pas une ligne de "
                    f"{'revenus' if expected_kind == 'income' else 'dépenses'}"
                )
        topup = _need(session, BudgetLine, data.topup_line_id, "ligne de la rallonge")
        if topup is not None and topup.kind != "expense":
            raise DomainError("une rallonge vise une ligne de dépenses")
        _need(session, Goal, data.goal_id, "objectif")
        _need(session, Person, data.paid_by, "personne")
        for share in data.shares:
            _need(session, Person, share.person_id, "personne")
    elif isinstance(data, GoalEntryData):
        _need(session, Goal, data.goal_id, "objectif")
    elif isinstance(data, MerchantRuleData):
        _need(session, BudgetLine, data.budget_line_id, "ligne de budget")


def apply(
    session: Session,
    spec: EntitySpec,
    obj: Synced | None,
    obj_id: str,
    data: Data,
    *,
    updated_at: datetime | None = None,
    device_id: str | None = None,
    person_id: str | None = None,
    allow_duplicate_payment: bool = False,
) -> Synced:
    """Crée ou remplace l'objet `obj_id` avec `data` (champs absents = valeurs par défaut).

    Lève DuplicatePayment si l'objet est une nouvelle opération liée à une facture déjà
    payée sur la période (ADR-050), sauf `allow_duplicate_payment`.
    """
    check_references(session, spec, obj_id, data)
    creating = obj is None or obj.deleted_at is not None
    if (
        creating
        and not allow_duplicate_payment
        and isinstance(data, OperationData)
        and data.recurring_id is not None
    ):
        existing = payment_in_window(session, data.recurring_id, data.day, exclude_id=obj_id)
        if existing is not None:
            raise DuplicatePayment(existing)
    keep = (
        {f for f in spec.keep_if_absent if f not in data.model_fields_set}
        if not creating
        else set()
    )
    if obj is None:
        obj = spec.model()
        obj.id = obj_id
        session.add(obj)
    values = data.model_dump(exclude={"allocations", "shares", *keep})
    for field, value in values.items():
        setattr(obj, field, value.value if hasattr(value, "value") else value)
    if isinstance(obj, Operation) and isinstance(data, OperationData):
        _replace_children(session, obj, data)
    obj.updated_at = updated_at or utcnow()
    obj.device_id = device_id
    obj.updated_by = person_id
    obj.deleted_at = None
    return obj


def _replace_children(session: Session, op: Operation, data: OperationData) -> None:
    # Vider puis vider en base avant d'ajouter : sinon les nouvelles lignes, de même clé
    # (operation_id, position), seraient insérées avant la suppression des anciennes.
    if op.allocations or op.shares:
        op.allocations.clear()
        op.shares.clear()
        session.flush()
    op.allocations.extend(
        OperationAllocation(position=i, budget_line_id=a.budget_line_id, amount=a.amount)
        for i, a in enumerate(data.allocations)
    )
    op.shares.extend(OperationShare(person_id=s.person_id, weight=s.weight) for s in data.shares)


def soft_delete(
    obj: Synced,
    *,
    updated_at: datetime | None = None,
    device_id: str | None = None,
    person_id: str | None = None,
) -> None:
    when = updated_at or utcnow()
    obj.deleted_at = when
    obj.updated_at = when
    obj.device_id = device_id
    obj.updated_by = person_id


def live(session: Session, model: type[Synced]) -> Sequence[Any]:
    """Objets non supprimés d'une table."""
    return session.scalars(select(model).where(model.deleted_at.is_(None))).all()
