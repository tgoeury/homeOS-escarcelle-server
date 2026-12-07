"""Import, rapprochement et revue des relevés (S-05, specifications.md § 5).

Pour chaque ligne du relevé :
1. dédoublonnage : identifiant de transaction de la banque, sinon empreinte (compte, date,
   montant, libellé normalisé, rang dans la journée) — ré-importer ne crée rien ;
2. rapprochement : opération du même compte (ou sans compte), même montant et même sens,
   date à ± `match_tolerance_days` ; le libellé départage plusieurs candidates ;
3. sinon, suggestion de ligne de budget (règles apprises, factures récurrentes) ; statut
   « new » pour un compte joint, « personal » pour un compte personnel.
"""

import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from escarcelle.db.base import uuid7
from escarcelle.db.models import (
    Account,
    BudgetLine,
    MerchantRule,
    Operation,
    Recurring,
    StatementImport,
    StatementLine,
)
from escarcelle.domain.labels import normalize_label
from escarcelle.entities import BY_NAME, DomainError, apply, soft_delete
from escarcelle.imports.parsers import RawLine, parse
from escarcelle.services import calc
from escarcelle.services import recurring as rec

LINKED = ("matched", "created")


def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def fingerprint(account_id: str | None, line: RawLine, rank: int) -> str:
    key = (
        f"ref:{line.bank_ref}"
        if line.bank_ref
        else (f"{line.day.isoformat()}|{line.amount}|{normalize_label(line.label)}|{rank}")
    )
    return hashlib.sha256(f"{account_id or '-'}|{key}".encode()).hexdigest()


@dataclass
class Match:
    status: str
    operation_id: str | None = None
    candidates: list[str] | None = None
    score: int = 0


def match(line: RawLine, normalized: str, pool: list[Operation], tolerance: int) -> Match:
    direction = "out" if line.amount < 0 else "in"
    cands = [
        op
        for op in pool
        if op.amount == abs(line.amount)
        and op.direction == direction
        and abs((op.day - line.day).days) <= tolerance
    ]
    if not cands:
        return Match("new")
    scored = sorted(
        (
            (
                similarity(normalized, normalize_label(op.origin or op.note or "")),
                -abs((op.day - line.day).days),
                op,
            )
            for op in cands
        ),
        key=lambda x: (x[0], x[1]),
        reverse=True,
    )
    best_sim, best_gap, best = scored[0]
    close = -best_gap <= 1
    clear_winner = len(scored) == 1 or scored[1][0] <= best_sim - 0.3
    if (len(scored) == 1 and (best_sim >= 0.5 or close)) or (best_sim >= 0.8 and clear_winner):
        return Match("matched", best.id, [best.id], round(best_sim * 100))
    return Match("to_confirm", None, [op.id for _, _, op in scored[:5]], round(best_sim * 100))


def suggest(
    normalized: str, amount: int, rules: list[MerchantRule], recurring: list[Recurring]
) -> tuple[str | None, str | None]:
    """(ligne de budget suggérée, échéance récurrente reconnue)."""
    for r in recurring:
        tolerance = abs(r.amount) // 10 if r.estimated else 0
        if (
            abs(abs(amount) - r.amount) <= tolerance
            and similarity(normalized, normalize_label(r.name)) >= 0.6
        ):
            return r.budget_line_id, r.id
    hits = [rule for rule in rules if rule.pattern and rule.pattern in normalized]
    best = max(hits, key=lambda r: (len(r.pattern), r.hits), default=None)
    return (best.budget_line_id if best else None), None


class DuplicateFile(Exception):
    def __init__(self, existing: StatementImport) -> None:
        super().__init__("relevé déjà importé")
        self.existing = existing


def import_statement(
    session: Session, filename: str, content: bytes, account_id: str | None, created_by: str | None
) -> StatementImport:
    sha = hashlib.sha256(content).hexdigest()
    existing = session.scalar(
        select(StatementImport).where(
            StatementImport.sha256 == sha, StatementImport.account_id == account_id
        )
    )
    if existing is not None:
        raise DuplicateFile(existing)  # renvoi de la file d'attente du téléphone : idempotent
    account = session.get(Account, account_id) if account_id else None
    if account_id and (account is None or account.deleted_at is not None):
        raise DomainError("compte inconnu")
    fmt, raw = parse(filename, content)
    tolerance = calc.household(session).match_tolerance_days

    seen = set(
        session.scalars(
            select(StatementLine.fingerprint)
            .join(StatementImport)
            .where(StatementImport.account_id == account_id)
        )
    )
    imp = StatementImport(
        id=uuid7(),
        account_id=account_id,
        filename=filename[:200],
        format=fmt,
        sha256=sha,
        created_by=created_by,
    )
    session.add(imp)
    if raw:
        imp.period_start, imp.period_end = min(x.day for x in raw), max(x.day for x in raw)
        start = imp.period_start - timedelta(days=tolerance)
        end = imp.period_end + timedelta(days=tolerance)
        linked = set(
            session.scalars(
                select(StatementLine.operation_id).where(StatementLine.status.in_(LINKED))
            )
        )
        pool = [
            op
            for op in session.scalars(
                select(Operation).where(
                    Operation.deleted_at.is_(None), Operation.day >= start, Operation.day <= end
                )
            )
            if op.id not in linked and op.account_id in (account_id, None)
        ]
    else:
        pool = []
    rules = list(session.scalars(select(MerchantRule).where(MerchantRule.deleted_at.is_(None))))
    recurring = list(
        session.scalars(select(Recurring).where(Recurring.deleted_at.is_(None), Recurring.active))
    )
    ranks: Counter[tuple[date, int, str]] = Counter()
    position = 0
    for line in raw:
        normalized = normalize_label(line.label)
        key = (line.day, line.amount, normalized)
        fp = fingerprint(account_id, line, ranks[key])
        ranks[key] += 1
        if fp in seen:
            imp.duplicate_count += 1
            continue
        seen.add(fp)
        m = match(line, normalized, pool, tolerance)
        if m.status == "matched":
            pool = [op for op in pool if op.id != m.operation_id]
        line_id, recurring_id = suggest(normalized, line.amount, rules, recurring)
        status = m.status
        if (
            status == "new"
            and account is not None
            and account.owner_id is not None
            and recurring_id is None
        ):
            status = "personal"  # compte personnel : hors budget par défaut (spécifications § 5)
        session.add(
            StatementLine(
                id=uuid7(),
                import_id=imp.id,
                position=position,
                day=line.day,
                label=line.label[:300],
                normalized=normalized[:300],
                amount=line.amount,
                bank_ref=line.bank_ref,
                fingerprint=fp,
                status=status,
                operation_id=m.operation_id,
                candidates=m.candidates or [],
                suggested_line_id=line_id,
                recurring_id=recurring_id,
                score=m.score,
            )
        )
        position += 1
    imp.line_count = position
    session.flush()
    session.refresh(imp)
    return imp


# ── Revue ────────────────────────────────────────────────────────────────────────────────
def _learn(session: Session, pattern: str, line_id: str, device_id: str) -> None:
    """Commerçant → ligne de budget, comme dans l'app (ADR-038)."""
    if len(pattern) < 3:
        return
    rule = session.scalar(
        select(MerchantRule).where(
            MerchantRule.pattern == pattern, MerchantRule.deleted_at.is_(None)
        )
    )
    spec = BY_NAME["merchant_rule"]
    data = spec.schema.model_validate(
        {"pattern": pattern, "budget_line_id": line_id, "hits": (rule.hits if rule else 0) + 1}
    )
    apply(session, spec, rule, rule.id if rule else uuid7(), data, device_id=device_id)


def create_operation(
    session: Session,
    line: StatementLine,
    budget_line_id: str | None,
    shared: bool | None,
    device_id: str,
    person_id: str | None,
) -> Operation:
    imp = session.get(StatementImport, line.import_id)
    account = session.get(Account, imp.account_id) if imp and imp.account_id else None
    target = session.get(BudgetLine, budget_line_id) if budget_line_id else None
    if line.amount < 0:
        kind, direction = "expense", "out"
        if target is None or target.kind != "expense":
            raise DomainError("choisissez une ligne de dépenses")
    else:
        direction = "in"
        kind = "income" if target is None or target.kind == "income" else "refund"
    payload: dict[str, Any] = {
        "date": line.day.isoformat(),
        "direction": direction,
        "kind": kind,
        "amount": abs(line.amount),
        "origin": " ".join(line.label.split())[:120],
        "account_id": imp.account_id if imp else None,
        "paid_by": account.owner_id if account else None,
        "shared": (account is None or account.owner_id is None) if shared is None else shared,
        "source": "import",
        "recurring_id": line.recurring_id,
        "allocations": [{"budget_line_id": target.id, "amount": abs(line.amount)}]
        if target
        else [],
    }
    # Le relevé donne le montant réel : il remplace l'échéance enregistrée d'office par le
    # serveur (ADR-048), au montant prévu ou estimé. Un paiement saisi par quelqu'un reste, et
    # la création est alors refusée comme doublon (ADR-050).
    auto = (
        rec.payment_in_window(session, line.recurring_id, line.day)
        if line.recurring_id is not None
        else None
    )
    replaces = auto is not None and auto.device_id == rec.SERVER_DEVICE
    spec = BY_NAME["operation"]
    op = apply(
        session,
        spec,
        None,
        uuid7(),
        spec.schema.model_validate(payload),
        device_id=device_id,
        person_id=person_id,
        allow_duplicate_payment=replaces,
    )
    if auto is not None and replaces:
        soft_delete(auto, device_id=device_id, person_id=person_id)
    line.status, line.operation_id = "created", op.id
    if target is not None:
        _learn(session, line.normalized, target.id, device_id)
    session.flush()
    assert isinstance(op, Operation)
    return op


def resolve(
    session: Session,
    line: StatementLine,
    action: str,
    *,
    operation_id: str | None = None,
    budget_line_id: str | None = None,
    shared: bool | None = None,
    device_id: str,
    person_id: str | None = None,
) -> StatementLine:
    if action == "confirm":
        op = session.get(Operation, operation_id or "")
        if op is None or op.deleted_at is not None:
            raise DomainError("opération à rapprocher introuvable")
        taken = session.scalar(
            select(StatementLine.id).where(
                StatementLine.operation_id == op.id,
                StatementLine.status.in_(LINKED),
                StatementLine.id != line.id,
            )
        )
        if taken:
            raise DomainError("opération déjà rapprochée d'une autre ligne")
        line.status, line.operation_id = "matched", op.id
    elif action == "create":
        create_operation(
            session, line, budget_line_id or line.suggested_line_id, shared, device_id, person_id
        )
    elif action in ("personal", "ignored", "new"):
        line.status, line.operation_id = action, None
    else:
        raise DomainError(f"action inconnue : {action}")
    session.flush()
    return line


def create_all(
    session: Session, imp: StatementImport, device_id: str, person_id: str | None = None
) -> int:
    """Crée en lot les opérations des lignes nouvelles qui ont une ligne suggérée."""
    count = 0
    for line in imp.lines:
        if line.status == "new" and line.suggested_line_id:
            try:
                create_operation(session, line, line.suggested_line_id, None, device_id, person_id)
                count += 1
            except DomainError:
                continue
    return count


def line_json(line: StatementLine) -> dict[str, Any]:
    return {
        "id": line.id,
        "position": line.position,
        "date": line.day.isoformat(),
        "label": line.label,
        "normalized": line.normalized,
        "amount": line.amount,
        "status": line.status,
        "operation_id": line.operation_id,
        "candidates": line.candidates,
        "suggested_line_id": line.suggested_line_id,
        "recurring_id": line.recurring_id,
        "score": line.score,
    }


def import_json(imp: StatementImport, with_lines: bool = True) -> dict[str, Any]:
    counts = Counter(line.status for line in imp.lines)
    out: dict[str, Any] = {
        "id": imp.id,
        "account_id": imp.account_id,
        "filename": imp.filename,
        "format": imp.format,
        "period_start": imp.period_start.isoformat() if imp.period_start else None,
        "period_end": imp.period_end.isoformat() if imp.period_end else None,
        "line_count": imp.line_count,
        "duplicate_count": imp.duplicate_count,
        "created_at": imp.created_at.isoformat(timespec="seconds"),
        "counts": dict(counts),
        "to_review": counts.get("to_confirm", 0) + counts.get("new", 0),
    }
    if with_lines:
        out["lines"] = [line_json(x) for x in imp.lines]
    return out
