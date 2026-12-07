"""Synchronisation hors ligne d'abord (ADR-008).

Un échange = le téléphone pousse ses modifications, puis tire celles des autres depuis son
curseur (révision serveur). Règles :

- idempotent : renvoyer un lot déjà appliqué (réponse perdue) ne change rien ;
- « la dernière modification gagne » par objet, sur `updated_at` puis `device_id` ;
  la modification écartée est journalisée (SyncConflict) et l'état gagnant renvoyé ;
- chaque modification est appliquée dans son propre point de sauvegarde : une donnée
  invalide est refusée seule, sans bloquer le reste du lot.
"""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from escarcelle.api.schemas import Id
from escarcelle.db.base import Synced, current_revision
from escarcelle.db.models import HOUSEHOLD_ID, SyncConflict
from escarcelle.entities import (
    BY_NAME,
    ENTITIES,
    ORDER,
    DomainError,
    DuplicatePayment,
    EntitySpec,
    apply,
    envelope,
    soft_delete,
)
from escarcelle.services.recurring import SERVER_DEVICE

MAX_CHANGES = 1000
DEFAULT_PAGE = 2000


class Change(BaseModel):
    entity: str
    id: Id
    op: Literal["upsert", "delete"]
    updated_at: AwareDatetime
    data: dict[str, Any] | None = None


class SyncRequest(BaseModel):
    person_id: Id | None = None
    since_revision: Annotated[int, Field(ge=0)] = 0
    changes: list[Change] = Field(default_factory=list, max_length=MAX_CHANGES)
    limit: Annotated[int, Field(ge=1, le=10_000)] = DEFAULT_PAGE


class ChangeResult(BaseModel):
    entity: str
    id: str
    status: Literal["applied", "stale", "invalid"]
    error: str | None = None
    current: dict[str, Any] | None = None  # état retenu par le serveur, si différent


class SyncResponse(BaseModel):
    revision: int  # nouveau curseur à conserver par le téléphone
    has_more: bool  # rappeler /sync avec ce curseur pour la suite
    server_time: str
    results: list[ChangeResult]
    changes: list[dict[str, Any]]  # {"entity", "id", "data", "meta"}


def _ms(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def _sort_key(change: Change) -> tuple[int, int]:
    # Lignes de budget : les parentes avant leurs sous-lignes.
    child = int(bool(change.entity == "budget_line" and (change.data or {}).get("parent_id")))
    return ORDER.get(change.entity, len(ORDER)), child


def push(
    session: Session, changes: Iterable[Change], device_id: str, person_id: str | None
) -> list[ChangeResult]:
    results: list[ChangeResult] = []
    for change in sorted(changes, key=_sort_key):
        spec = BY_NAME.get(change.entity)
        if spec is None:
            results.append(_invalid(change, f"type d'objet inconnu : {change.entity}"))
            continue
        try:
            with session.begin_nested():
                result = _apply_one(session, spec, change, device_id, person_id)
        except (ValidationError, DomainError, IntegrityError, ValueError) as exc:
            results.append(_invalid(change, _message(exc)))
            continue
        results.append(result)
    return results


def _apply_one(
    session: Session, spec: EntitySpec, change: Change, device_id: str, person_id: str | None
) -> ChangeResult:
    incoming_at = _ms(change.updated_at)
    if spec.name == "household" and change.id != HOUSEHOLD_ID:
        raise DomainError("le foyer a un identifiant fixe")
    obj = session.get(spec.model, change.id)

    if obj is not None:
        mine = (incoming_at, device_id)
        theirs = (obj.updated_at, obj.device_id or "")
        if mine == theirs:
            return ChangeResult(entity=spec.name, id=change.id, status="applied")  # déjà reçu
        if mine < theirs:
            session.add(
                SyncConflict(
                    entity=spec.name,
                    entity_id=change.id,
                    losing_device_id=device_id,
                    losing_updated_at=incoming_at,
                    winning_device_id=obj.device_id,
                    winning_updated_at=obj.updated_at,
                    losing_data=change.data,
                )
            )
            return ChangeResult(
                entity=spec.name, id=change.id, status="stale", current=envelope(spec, obj)
            )

    if change.op == "delete":
        if spec.name == "household":
            raise DomainError("le foyer ne se supprime pas")
        if obj is not None:
            soft_delete(obj, updated_at=incoming_at, device_id=device_id, person_id=person_id)
            session.flush()
        return ChangeResult(entity=spec.name, id=change.id, status="applied")

    if change.data is None:
        raise DomainError("upsert sans données")
    data = spec.schema.model_validate(change.data)
    try:
        apply(
            session,
            spec,
            obj,
            change.id,
            data,
            updated_at=incoming_at,
            device_id=device_id,
            person_id=person_id,
        )
    except DuplicatePayment:
        return _ignore_duplicate_payment(session, spec, obj, change, data, device_id, person_id)
    session.flush()
    return ChangeResult(entity=spec.name, id=change.id, status="applied")


def _ignore_duplicate_payment(
    session: Session,
    spec: EntitySpec,
    obj: Synced | None,
    change: Change,
    data: Any,
    device_id: str,
    person_id: str | None,
) -> ChangeResult:
    """Seconde opération liée à une échéance déjà payée (ADR-050) : ignorée.

    Elle est gardée comme objet supprimé par le serveur, plus récent que la version du
    téléphone, et renvoyée comme état retenu (« stale ») : le téléphone remplace sa copie par
    cette version supprimée, l'opération disparaît de son côté sans erreur à afficher. Un
    renvoi du même lot retombe sur cet état. L'écart est journalisé comme un conflit.
    """
    incoming_at = _ms(change.updated_at)
    written = apply(
        session,
        spec,
        obj,
        change.id,
        data,
        updated_at=incoming_at,
        device_id=device_id,
        person_id=person_id,
        allow_duplicate_payment=True,
    )
    soft_delete(
        written,
        updated_at=max(_ms(datetime.now(UTC)), incoming_at + timedelta(milliseconds=1)),
        device_id=SERVER_DEVICE,
    )
    session.add(
        SyncConflict(
            entity=spec.name,
            entity_id=change.id,
            losing_device_id=device_id,
            losing_updated_at=incoming_at,
            winning_device_id=SERVER_DEVICE,
            winning_updated_at=written.updated_at,
            losing_data=change.data,
        )
    )
    session.flush()
    return ChangeResult(
        entity=spec.name, id=change.id, status="stale", current=envelope(spec, written)
    )


def _invalid(change: Change, message: str) -> ChangeResult:
    return ChangeResult(entity=change.entity, id=change.id, status="invalid", error=message)


def _message(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" if e["loc"] else e["msg"]
            for e in exc.errors()
        )
    if isinstance(exc, IntegrityError):
        return "référence vers un objet inexistant ou contrainte non respectée"
    return str(exc)


def pull(
    session: Session, since: int, limit: int, exclude: set[tuple[str, str]] | None = None
) -> tuple[int, bool, list[dict[str, Any]]]:
    """Objets modifiés après `since`, par révisions entières, `limit` objets environ.

    Renvoie (curseur, encore des objets à tirer, objets). Une même révision n'est jamais
    coupée en deux pages : elle peut faire légèrement dépasser `limit`.
    """
    latest = current_revision(session)
    revisions: list[int] = []
    for spec in ENTITIES:
        revisions.extend(
            session.scalars(
                select(spec.model.revision)
                .where(spec.model.revision > since)
                .order_by(spec.model.revision)
                .limit(limit + 1)
            )
        )
    revisions.sort()
    if len(revisions) > limit:
        upper = revisions[limit - 1]
        has_more = upper < latest  # au pire, un dernier appel renverra une page vide
    else:
        upper, has_more = latest, False
    items: list[tuple[int, dict[str, Any]]] = []
    for spec in ENTITIES:
        rows = session.scalars(
            select(spec.model).where(spec.model.revision > since, spec.model.revision <= upper)
        )
        for obj in rows:
            if exclude and (spec.name, obj.id) in exclude:
                continue
            items.append((obj.revision, {"entity": spec.name, **envelope(spec, obj)}))
    items.sort(key=lambda item: (item[0], ORDER[item[1]["entity"]]))
    return upper, has_more, [item for _, item in items]


def sync(session: Session, request: SyncRequest, device_id: str, now: datetime) -> SyncResponse:
    results = push(session, request.changes, device_id, request.person_id)
    applied = {(r.entity, r.id) for r in results if r.status == "applied"}
    revision, has_more, changes = pull(session, request.since_revision, request.limit, applied)
    return SyncResponse(
        revision=revision,
        has_more=has_more,
        server_time=now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        results=results,
        changes=changes,
    )
