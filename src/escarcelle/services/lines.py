"""Suppression d'une ligne de budget (ADR-030), commune à l'API et au dashboard."""

from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.api.schemas import BudgetLineData, OperationData
from escarcelle.db.base import Synced
from escarcelle.db.models import (
    BudgetLimit,
    BudgetLine,
    MerchantRule,
    Operation,
    OperationAllocation,
    Recurring,
)
from escarcelle.entities import BY_NAME, ENTITIES, DomainError, apply, live, soft_delete


class LineInUse(Exception):
    def __init__(self, message: str, **counts: int) -> None:
        super().__init__(message)
        self.counts = counts


def operations_using(session: Session, line_id: str) -> list[Operation]:
    by_alloc = select(OperationAllocation.operation_id).where(
        OperationAllocation.budget_line_id == line_id
    )
    return list(
        session.scalars(
            select(Operation).where(
                Operation.deleted_at.is_(None),
                (Operation.id.in_(by_alloc)) | (Operation.topup_line_id == line_id),
            )
        )
    )


def _reassign_operation(session: Session, op: Operation, old: str, new: str, who: Any) -> None:
    data = OperationData.model_validate(op)
    merged: dict[str, int] = {}
    for alloc in data.allocations:
        key = new if alloc.budget_line_id == old else alloc.budget_line_id
        merged[key] = merged.get(key, 0) + alloc.amount
    updated = OperationData.model_validate(
        {
            **data.model_dump(by_alias=True, mode="json"),
            "allocations": [{"budget_line_id": k, "amount": v} for k, v in merged.items()],
            "topup_line_id": new if data.topup_line_id == old else data.topup_line_id,
        }
    )
    apply(session, BY_NAME["operation"], op, op.id, updated, **who)


def delete_line(
    session: Session,
    line: BudgetLine,
    *,
    reassign_to: str | None,
    archive: bool,
    device_id: str,
    person_id: str | None,
) -> dict[str, Any]:
    """Archive, ou supprime en réaffectant ce qui vise la ligne. Lève LineInUse / DomainError."""
    who: dict[str, Any] = {"device_id": device_id, "person_id": person_id}
    spec = BY_NAME["budget_line"]
    if archive:
        data = BudgetLineData.model_validate(line).model_copy(update={"archived": True})
        apply(session, spec, line, line.id, data, **who)
        session.flush()
        return {"deleted": False, "archived": True, "reassigned_operations": 0}

    children = [c for c in live(session, BudgetLine) if c.parent_id == line.id]
    if children:
        raise LineInUse("supprimez ou déplacez d'abord les sous-lignes", children=len(children))
    ops = operations_using(session, line.id)
    others: list[Synced] = [
        *(x for x in live(session, BudgetLimit) if x.budget_line_id == line.id),
        *(x for x in live(session, Recurring) if x.budget_line_id == line.id),
        *(x for x in live(session, MerchantRule) if x.budget_line_id == line.id),
    ]
    if (ops or others) and reassign_to is None:
        raise LineInUse(
            "ligne utilisée : indiquez reassign_to, ou archivez-la",
            operations=len(ops),
            other_references=len(others),
        )
    if reassign_to is not None:
        target = session.get(BudgetLine, reassign_to)
        if (
            target is None
            or target.deleted_at is not None
            or target.id == line.id
            or target.kind != line.kind
        ):
            raise DomainError("ligne de reprise invalide (même type requis)")
        try:
            for op in ops:
                _reassign_operation(session, op, line.id, target.id, who)
            for obj in others:
                spec_other = next(s for s in ENTITIES if isinstance(obj, s.model))
                moved = spec_other.schema.model_validate(obj).model_copy(
                    update={"budget_line_id": target.id}
                )
                apply(session, spec_other, obj, obj.id, moved, **who)
        except ValidationError as exc:
            raise DomainError(str(exc)) from exc
    soft_delete(line, **who)
    session.flush()
    return {"deleted": True, "archived": False, "reassigned_operations": len(ops)}
