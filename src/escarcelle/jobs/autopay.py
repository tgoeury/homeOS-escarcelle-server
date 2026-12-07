"""Enregistrement automatique des échéances de factures et abonnements (ADR-048)."""

import asyncio
import logging
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.config import Settings
from escarcelle.db.base import uuid7
from escarcelle.db.models import Account, Operation, Recurring
from escarcelle.db.session import Database
from escarcelle.entities import BY_NAME, apply
from escarcelle.services.recurring import SERVER_DEVICE, billing_window, pending

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 3600


def autopay(session: Session, today: date) -> list[Operation]:
    """Enregistre les échéances arrivées à terme et pas encore payées (ADR-048).

    Une échéance d'une facture active rattachée à une ligne de budget est *à venir* tant
    qu'aucune opération liée ne tombe dans sa période de facturation (ADR-044). Dès que sa
    date est atteinte, l'opération est créée à cette date, comme « Marquer payée ». Seule la
    période de facturation en cours est rattrapée : une échéance d'une période close n'est
    plus attendue, et n'est pas créée après coup.
    """
    rows = session.scalars(
        select(Recurring).where(
            Recurring.deleted_at.is_(None),
            Recurring.active,
            Recurring.budget_line_id.is_not(None),
        )
    ).all()
    if not rows:
        return []
    paid: dict[str, list[date]] = {}
    for rec_id, day in session.execute(
        select(Operation.recurring_id, Operation.day).where(
            Operation.deleted_at.is_(None), Operation.recurring_id.is_not(None)
        )
    ):
        if rec_id is not None:
            paid.setdefault(rec_id, []).append(day)
    spec = BY_NAME["operation"]
    created: list[Operation] = []
    for r in rows:
        assert r.budget_line_id is not None
        window = billing_window(r.frequency, today)
        due = [
            d
            for d in pending(
                r.anchor_date, r.frequency, r.end_date, paid.get(r.id, []), window, today
            )
            if d <= today
        ]
        if not due:
            continue
        payer = r.paid_by
        if payer is None and r.account_id is not None:
            account = session.get(Account, r.account_id)
            payer = account.owner_id if account is not None else None
        data = spec.schema.model_validate(
            {
                "date": due[0].isoformat(),
                "direction": "out",
                "kind": "expense",
                "amount": r.amount,
                "origin": r.name,
                "account_id": r.account_id,
                "paid_by": payer,
                "shared": r.shared,
                "source": "recurring",
                "recurring_id": r.id,
                "allocations": [{"budget_line_id": r.budget_line_id, "amount": r.amount}],
            }
        )
        op = apply(session, spec, None, uuid7(), data, device_id=SERVER_DEVICE)
        assert isinstance(op, Operation)
        paid.setdefault(r.id, []).append(due[0])
        created.append(op)
    session.flush()
    return created


def run_once(database: Database, settings: Settings) -> int:
    """Crée les opérations des échéances atteintes ; renvoie leur nombre."""
    with database.session() as session:
        created = autopay(session, datetime.now(settings.tz).date())
        for op in created:
            log.info("échéance enregistrée : %s, %s, %d c", op.origin, op.day, op.amount)
        return len(created)


async def autopay_loop(database: Database, settings: Settings) -> None:
    """Boucle de fond : au démarrage, puis toutes les heures (une échéance du jour passe au
    plus une heure après minuit, heure du foyer)."""
    while True:
        try:
            await asyncio.to_thread(run_once, database, settings)
        except Exception:
            log.exception("enregistrement automatique des échéances en échec")
        await asyncio.sleep(INTERVAL_SECONDS)
