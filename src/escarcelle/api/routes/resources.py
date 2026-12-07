"""CRUD REST de chaque type d'objet, généré depuis le registre (entities.py).

    GET    /<chemin>              liste (include_deleted=true pour voir les suppressions)
    GET    /<chemin>/{id}
    POST   /<chemin>              création, identifiant attribué par le serveur
    PUT    /<chemin>/{id}         création ou remplacement avec l'identifiant fourni
    DELETE /<chemin>/{id}         suppression logique (propagée aux téléphones)

Le foyer est un objet unique : GET et PUT /household seulement.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.api.deps import Caller, get_caller, get_session
from escarcelle.api.schemas import HouseholdData, Id
from escarcelle.db.base import Synced, uuid7
from escarcelle.db.models import (
    HOUSEHOLD_ID,
    BudgetLine,
)
from escarcelle.entities import (
    BY_NAME,
    ENTITIES,
    DomainError,
    DuplicatePayment,
    EntitySpec,
    apply,
    envelope,
    soft_delete,
)
from escarcelle.services import lines

router = APIRouter()


def _unprocessable(exc: Exception) -> HTTPException:
    detail: Any = exc.errors() if isinstance(exc, ValidationError) else str(exc)
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail)


def _get(session: Session, spec: EntitySpec, obj_id: str, include_deleted: bool = False) -> Any:
    obj = session.get(spec.model, obj_id)
    if obj is None or (obj.deleted_at is not None and not include_deleted):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{spec.name} {obj_id} introuvable")
    return obj


def _write(
    session: Session, spec: EntitySpec, obj: Synced | None, obj_id: str, body: Any, caller: Caller
) -> dict[str, Any]:
    try:
        written = apply(
            session,
            spec,
            obj,
            obj_id,
            body,
            device_id=caller.device_id,
            person_id=caller.person_id,
        )
        session.flush()
    except DuplicatePayment as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, {"message": str(exc), "operation_id": exc.existing.id}
        ) from exc
    except DomainError as exc:
        raise _unprocessable(exc) from exc
    return envelope(spec, written)


def _crud(spec: EntitySpec) -> APIRouter:
    r = APIRouter(prefix=f"/{spec.path}", tags=[spec.path])

    def list_objects(
        include_deleted: bool = False,
        session: Session = Depends(get_session),
        _caller: Caller = Depends(get_caller),
    ) -> list[dict[str, Any]]:
        query = select(spec.model)
        if not include_deleted:
            query = query.where(spec.model.deleted_at.is_(None))
        return [envelope(spec, o) for o in session.scalars(query.order_by(spec.model.id))]

    def get_object(
        obj_id: Id,
        session: Session = Depends(get_session),
        _caller: Caller = Depends(get_caller),
    ) -> dict[str, Any]:
        return envelope(spec, _get(session, spec, obj_id, include_deleted=True))

    def create_object(
        body: Any,
        session: Session = Depends(get_session),
        caller: Caller = Depends(get_caller),
    ) -> dict[str, Any]:
        return _write(session, spec, None, uuid7(), body, caller)

    def put_object(
        obj_id: Id,
        body: Any,
        session: Session = Depends(get_session),
        caller: Caller = Depends(get_caller),
    ) -> dict[str, Any]:
        return _write(session, spec, session.get(spec.model, obj_id), obj_id, body, caller)

    def delete_object(
        obj_id: Id,
        session: Session = Depends(get_session),
        caller: Caller = Depends(get_caller),
    ) -> Response:
        obj = _get(session, spec, obj_id)
        soft_delete(obj, device_id=caller.device_id, person_id=caller.person_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # Le type du corps dépend de l'objet : on l'injecte avant l'enregistrement de la route.
    create_object.__annotations__["body"] = spec.schema
    put_object.__annotations__["body"] = spec.schema

    r.add_api_route("", list_objects, methods=["GET"], summary=f"Lister ({spec.name})")
    r.add_api_route("/{obj_id}", get_object, methods=["GET"], summary=f"Lire ({spec.name})")
    r.add_api_route(
        "", create_object, methods=["POST"], status_code=201, summary=f"Créer ({spec.name})"
    )
    r.add_api_route(
        "/{obj_id}", put_object, methods=["PUT"], summary=f"Créer ou remplacer ({spec.name})"
    )
    if spec.name != "budget_line":  # suppression spécifique, plus bas
        r.add_api_route(
            "/{obj_id}",
            delete_object,
            methods=["DELETE"],
            status_code=204,
            summary=f"Supprimer ({spec.name})",
        )
    return r


HOUSEHOLD = BY_NAME["household"]


@router.get("/household", tags=["household"])
def get_household(
    session: Session = Depends(get_session), _caller: Caller = Depends(get_caller)
) -> dict[str, Any]:
    return envelope(HOUSEHOLD, _get(session, HOUSEHOLD, HOUSEHOLD_ID))


@router.put("/household", tags=["household"])
def put_household(
    body: HouseholdData,
    session: Session = Depends(get_session),
    caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    return _write(
        session, HOUSEHOLD, _get(session, HOUSEHOLD, HOUSEHOLD_ID), HOUSEHOLD_ID, body, caller
    )


@router.delete("/budget-lines/{obj_id}", tags=["budget-lines"])
def delete_budget_line(
    obj_id: Id,
    reassign_to: Id | None = Query(None, description="ligne qui reprend opérations et limites"),
    archive: bool = Query(False, description="archiver au lieu de supprimer"),
    session: Session = Depends(get_session),
    caller: Caller = Depends(get_caller),
) -> dict[str, Any]:
    """Supprime une ligne de budget (ADR-030).

    Une ligne utilisée (opérations, limites, échéances, règles) ne se supprime qu'en
    réaffectant ce qui la vise à une autre ligne (`reassign_to`), ou s'archive (`archive`).
    Une ligne parente ne se supprime qu'une fois ses sous-lignes supprimées ou déplacées.
    """
    line: BudgetLine = _get(session, BY_NAME["budget_line"], obj_id)
    try:
        result: dict[str, Any] = lines.delete_line(
            session,
            line,
            reassign_to=reassign_to,
            archive=archive,
            device_id=caller.device_id,
            person_id=caller.person_id,
        )
    except lines.LineInUse as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"message": str(exc), **exc.counts}) from exc
    except DomainError as exc:
        raise _unprocessable(exc) from exc
    if archive:
        result["line"] = envelope(BY_NAME["budget_line"], line)
    return result


for _spec in ENTITIES:
    if _spec.name != "household":
        router.include_router(_crud(_spec))
