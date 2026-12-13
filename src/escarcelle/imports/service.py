"""Import, rapprochement et revue des relevés (S-05, specifications.md § 5).

Pour chaque ligne du relevé :
1. dédoublonnage : identifiant de transaction de la banque, sinon empreinte (compte, date,
   montant, libellé normalisé, rang dans la journée) — ré-importer ne crée rien ;
2. doublons probables : opération du même compte (ou sans compte), même sens, même montant
   (ou montant proche et libellé proche), date à ± `match_tolerance_days` du débit ou de la
   date d'achat lue dans le libellé d'un paiement par carte. Rien n'est rapproché d'office
   (ADR-052) : la ligne passe « à confirmer », la candidate la plus probable en tête. La
   confirmer **fusionne** : l'opération saisie garde sa ligne de budget, son payeur, ses
   notes et pièces jointes, et prend le montant du relevé et la date d'achat ;
3. factures et abonnements : une ligne de débit peut aussi régler une facture due et non
   payée sur sa période (montant proche, libellé proche ou échéance à quelques jours) ; la
   fusionner crée le paiement lié à la facture, qui remplace celui enregistré d'office ;
4. ligne de budget prédite (factures récurrentes, opérations déjà classées de libellé
   et de montant proches, règles apprises), pré-remplie à la revue ; statut « new » pour un
   compte joint, « personal » pour un compte personnel.

« Analyser à nouveau » (`rescan`) refait 2 à 4 pour les lignes encore à revoir.
"""

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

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
from escarcelle.imports.parsers import RawLine, parse, purchase_day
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


def operation_day(label: str, posted: date) -> date:
    """Date d'une opération créée depuis une ligne : l'achat plutôt que le débit."""
    return purchase_day(label, posted) or posted


NEAR_CENTS = 200  # montant proche : ± 2 €, ou ± 10 % au-delà de 20 €
NEAR_SIMILARITY = 0.6


def near_amount(a: int, b: int) -> bool:
    return abs(a - b) <= max(NEAR_CENTS, max(a, b) // 10)


def _gap(op: Operation, days: tuple[date, ...]) -> int:
    return min(abs((op.day - d).days) for d in days)


def candidates(
    line: RawLine, normalized: str, pool: list[Operation], tolerance: int
) -> list[tuple[float, int, Operation]]:
    """Doublons possibles, le plus probable d'abord : (similarité, -écart, opération).

    Même montant, ou montant proche (faute de frappe, pourboire) si le libellé est proche
    aussi ; les montants identiques passent devant. L'écart en jours se mesure au débit ou à
    la date d'achat lue dans le libellé, la plus proche des deux : un achat du vendredi saisi
    le jour même et débité le mardi est à 0 jour.
    """
    direction = "out" if line.amount < 0 else "in"
    amount = abs(line.amount)
    days = (line.day,) + ((bought,) if (bought := purchase_day(line.label, line.day)) else ())
    found = []
    for op in pool:
        if op.direction != direction or (gap := _gap(op, days)) > tolerance:
            continue
        if op.amount != amount and not near_amount(op.amount, amount):
            continue
        sim = similarity(normalized, normalize_label(op.origin or op.note or ""))
        if op.amount != amount and sim < NEAR_SIMILARITY:
            continue
        found.append((sim, -gap, op))
    return sorted(found, key=lambda x: (x[2].amount == amount, x[0], x[1]), reverse=True)


def match(line: RawLine, normalized: str, pool: list[Operation], tolerance: int) -> Match:
    """Doublon proposé à la revue (« to_confirm »), jamais rapproché d'office (ADR-052).

    `operation_id` porte la candidate quand elle est sûre (seule au même montant, libellé
    proche ou à un jour près ; ou nettement meilleure) : elle n'est alors plus proposée en
    tête à une autre ligne du relevé.
    """
    scored = candidates(line, normalized, pool, tolerance)
    if not scored:
        return Match("new")
    ids = [op.id for _, _, op in scored[:5]]
    exact = [x for x in scored if x[2].amount == abs(line.amount)]
    best_sim, best_gap, best = scored[0]
    if exact:
        close = -best_gap <= 1
        clear_winner = len(exact) == 1 or exact[1][0] <= best_sim - 0.3
        if (len(exact) == 1 and (best_sim >= 0.5 or close)) or (best_sim >= 0.8 and clear_winner):
            return Match("to_confirm", best.id, ids, round(best_sim * 100))
    return Match("to_confirm", None, ids, round(best_sim * 100))


class Predictor:
    """Ligne de budget prédite d'après les opérations déjà classées (ADR-052).

    Les opérations non supprimées ayant une ventilation sont regroupées par libellé normalisé
    (`origin`, ou la note) et par sens. Pour une ligne de relevé, chaque groupe de libellé
    proche (similarité ≥ `MIN_SIMILARITY`) vote pour la ligne de budget de ses opérations
    (la plus grosse part d'une opération ventilée), avec un poids qui croît quand le montant
    est proche : « INTERMARCHE 4,20 € » et « INTERMARCHE 120 € » peuvent aller sur deux lignes.
    Seuls les groupes qui partagent un début de mot (4 lettres) sont comparés : l'import d'un
    gros relevé reste rapide sur le RPi.
    """

    MIN_SIMILARITY = 0.6

    def __init__(self, session: Session) -> None:
        self.groups: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        self.index: dict[str, set[tuple[str, str]]] = defaultdict(set)
        ops = session.scalars(
            select(Operation).where(Operation.deleted_at.is_(None), Operation.kind != "transfer")
        )
        for op in ops:
            if not op.allocations:
                continue
            label = normalize_label(op.origin or op.note or "")
            if len(label) < 3:
                continue
            main = max(op.allocations, key=lambda a: a.amount)
            key = (op.direction, label)
            self.groups[key].append((op.amount, main.budget_line_id))
            for prefix in self._prefixes(label):
                self.index[prefix].add(key)

    @staticmethod
    def _prefixes(label: str) -> set[str]:
        return {word[:4] for word in label.split() if len(word) >= 3}

    def predict(self, normalized: str, amount: int) -> tuple[str | None, int]:
        """(ligne de budget, confiance en %) ; (None, 0) sans opération comparable."""
        direction, amount = ("out" if amount < 0 else "in"), abs(amount)
        keys = {k for p in self._prefixes(normalized) for k in self.index.get(p, ())}
        votes: dict[str, float] = defaultdict(float)
        for key in keys:
            if key[0] != direction:
                continue
            sim = similarity(normalized, key[1])
            if sim < self.MIN_SIMILARITY:
                continue
            for op_amount, line_id in self.groups[key]:
                closeness = 1 - min(1.0, abs(op_amount - amount) / max(op_amount, amount, 1))
                votes[line_id] += sim * (0.2 + 0.8 * closeness)
        if not votes:
            return None, 0
        best = max(votes, key=lambda k: votes[k])
        return best, round(100 * votes[best] / sum(votes.values()))


def suggest(
    normalized: str,
    amount: int,
    rules: list[MerchantRule],
    recurring: list[Recurring],
    predictor: Predictor | None = None,
) -> tuple[str | None, str | None]:
    """(ligne de budget prédite, échéance récurrente reconnue).

    Dans l'ordre : échéance récurrente (montant et libellé), opérations déjà classées,
    règles commerçant apprises.
    """
    for r in recurring:
        tolerance = abs(r.amount) // 10 if r.estimated else 0
        if (
            abs(abs(amount) - r.amount) <= tolerance
            and similarity(normalized, normalize_label(r.name)) >= 0.6
        ):
            return r.budget_line_id, r.id
    if predictor is not None and (predicted := predictor.predict(normalized, amount)[0]):
        return predicted, None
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
        duplicate_count=0,
    )
    session.add(imp)
    if raw:
        imp.period_start, imp.period_end = min(x.day for x in raw), max(x.day for x in raw)
    ranks: Counter[tuple[date, int, str]] = Counter()
    fresh: list[tuple[RawLine, str, str]] = []
    for line in raw:
        normalized = normalize_label(line.label)
        key = (line.day, line.amount, normalized)
        fp = fingerprint(account_id, line, ranks[key])
        ranks[key] += 1
        if fp in seen:
            imp.duplicate_count += 1
            continue
        seen.add(fp)
        fresh.append((line, normalized, fp))

    found = analyze(session, account_id, [(line, normalized) for line, normalized, _ in fresh])
    for position, ((line, normalized, fp), a) in enumerate(zip(fresh, found, strict=True)):
        status = a.status
        if (
            status == "new"
            and account is not None
            and account.owner_id is not None
            and a.recurring_id is None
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
                operation_id=None,  # posée à la confirmation : candidates[0] est proposée
                candidates=a.match.candidates or [],
                bill_candidates=a.bills,
                suggested_line_id=a.suggested_line_id,
                recurring_id=a.recurring_id,
                score=a.match.score,
            )
        )
    imp.line_count = len(fresh)
    session.flush()
    session.refresh(imp)
    return imp


# ── Analyse : doublons, factures, ligne de budget ────────────────────────────────────────
BILL_ESTIMATE_PCT = 20  # facture estimée : montant du relevé à ± 20 %
BILL_DUE_DAYS = 5  # montant exact, libellé différent : échéance à 5 jours au plus
MAX_BILLS = 3
CARD = re.compile(r"\s*(ACHAT\s+)?(CB|CARTE)\b", re.IGNORECASE)


@dataclass
class Analysis:
    match: Match
    bills: list[str]
    suggested_line_id: str | None
    recurring_id: str | None

    @property
    def status(self) -> str:
        """À confirmer s'il y a une saisie ou une facture à fusionner, sinon nouvelle."""
        return "to_confirm" if self.match.status == "to_confirm" or self.bills else "new"


def _pool(
    session: Session, account_id: str | None, raw: list[RawLine], tolerance: int
) -> list[Operation]:
    """Opérations qui peuvent encore être le doublon d'une ligne du relevé."""
    if not raw:
        return []
    start = min(operation_day(x.label, x.day) for x in raw) - timedelta(days=tolerance)
    end = max(x.day for x in raw) + timedelta(days=tolerance)
    linked = set(
        session.scalars(select(StatementLine.operation_id).where(StatementLine.status.in_(LINKED)))
    )
    return [
        op
        for op in session.scalars(
            select(Operation).where(
                Operation.deleted_at.is_(None), Operation.day >= start, Operation.day <= end
            )
        )
        if op.id not in linked and op.account_id in (account_id, None)
    ]


def bill_amount_ok(bill: Recurring, amount: int) -> bool:
    if bill.amount == amount or near_amount(bill.amount, amount):
        return True
    return bill.estimated and abs(bill.amount - amount) * 100 <= BILL_ESTIMATE_PCT * bill.amount


def bill_due(bill: Recurring, day: date) -> date | None:
    """Échéance de la facture dans la période de facturation de `day`, la plus proche."""
    window = rec.billing_window(bill.frequency, day)
    dues = rec.occurrences(bill.anchor_date, bill.frequency, bill.end_date, window)
    return min(dues, key=lambda d: abs((d - day).days)) if dues else None


def bill_candidates(
    line: RawLine,
    normalized: str,
    bills: list[Recurring],
    payments: dict[str, list[Operation]],
    op_candidates: list[str],
) -> list[str]:
    """Factures et abonnements que cette ligne pourrait régler, la plus probable d'abord.

    La facture est due dans la période de facturation de la ligne et n'y est pas encore payée
    (seul compte le paiement enregistré d'office par le serveur, que la ligne remplacera, s'il
    n'est pas déjà proposé comme doublon). Montant égal ou proche (± 20 % pour une facture
    estimée) et libellé proche ; ou, pour un prélèvement ou un virement, montant exact et
    échéance à quelques jours (un achat par carte au même montant qu'un abonnement n'en est
    pas le paiement, sauf libellé proche : « CB NETFLIX » pour « Netflix »).
    """
    if line.amount >= 0:  # factures et abonnements : des dépenses
        return []
    amount = abs(line.amount)
    bought = purchase_day(line.label, line.day)
    card = bought is not None or CARD.match(line.label) is not None
    day = bought or line.day
    scored = []
    for bill in bills:
        if not bill_amount_ok(bill, amount) or (due := bill_due(bill, day)) is None:
            continue
        window = rec.billing_window(bill.frequency, day)
        paid = [op for op in payments.get(bill.id, ()) if window.contains(op.day)]
        if any(op.device_id != rec.SERVER_DEVICE or op.id in op_candidates for op in paid):
            continue
        sim = similarity(normalized, normalize_label(bill.name))
        gap = abs((due - day).days)
        if sim >= NEAR_SIMILARITY or (not card and bill.amount == amount and gap <= BILL_DUE_DAYS):
            scored.append(((sim, bill.amount == amount, -gap), bill.id))
    return [bill_id for _, bill_id in sorted(scored, reverse=True)[:MAX_BILLS]]


def analyze(
    session: Session, account_id: str | None, items: list[tuple[RawLine, str]]
) -> list[Analysis]:
    """Doublons, factures à régler et ligne de budget de chaque ligne, dans l'ordre reçu."""
    tolerance = calc.household(session).match_tolerance_days
    pool = _pool(session, account_id, [line for line, _ in items], tolerance)
    rules = list(session.scalars(select(MerchantRule).where(MerchantRule.deleted_at.is_(None))))
    recurring = list(
        session.scalars(select(Recurring).where(Recurring.deleted_at.is_(None), Recurring.active))
    )
    bills = [r for r in recurring if r.account_id in (account_id, None)]
    payments: dict[str, list[Operation]] = defaultdict(list)
    for op in session.scalars(
        select(Operation).where(Operation.deleted_at.is_(None), Operation.recurring_id.is_not(None))
    ):
        assert op.recurring_id is not None
        payments[op.recurring_id].append(op)
    predictor = Predictor(session)

    # Une opération ne se rapproche que d'une ligne : la ligne la plus sûre d'elle se sert
    # d'abord (« PEAGE » avant « AREA » pour une saisie « Autoroute » à 3,10 €), pas la première
    # du fichier.
    def certainty(i: int) -> tuple[float, int]:
        scored = candidates(items[i][0], items[i][1], pool, tolerance)
        return (scored[0][0], scored[0][1]) if scored else (-1.0, 0)

    matches: dict[int, Match] = {}
    for i in sorted(range(len(items)), key=certainty, reverse=True):
        m = matches[i] = match(items[i][0], items[i][1], pool, tolerance)
        if m.operation_id is not None:  # candidate sûre : réservée à cette ligne
            pool = [op for op in pool if op.id != m.operation_id]

    out = []
    for i, (line, normalized) in enumerate(items):
        m = matches[i]
        line_id, recurring_id = suggest(normalized, line.amount, rules, recurring, predictor)
        found = bill_candidates(line, normalized, bills, payments, m.candidates or [])
        out.append(Analysis(m, found, line_id, recurring_id))
    return out


def rescan(session: Session, imp: StatementImport) -> int:
    """« Analyser à nouveau » : refait l'analyse des lignes encore à revoir.

    Les saisies, factures et règles ajoutées depuis l'import sont prises en compte ; les lignes
    déjà traitées (fusionnées, créées, personnelles, ignorées) ne changent pas.
    """
    open_lines = [line for line in imp.lines if line.status in ("new", "to_confirm")]
    items = [(RawLine(line.day, line.label, line.amount), line.normalized) for line in open_lines]
    for line, a in zip(open_lines, analyze(session, imp.account_id, items), strict=True):
        line.status = a.status
        line.operation_id = None
        line.candidates = a.match.candidates or []
        line.bill_candidates = a.bills
        line.suggested_line_id = a.suggested_line_id
        line.recurring_id = a.recurring_id
        line.score = a.match.score
    session.flush()
    return len(open_lines)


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
    day = operation_day(line.label, line.day)
    payload: dict[str, Any] = {
        "date": day.isoformat(),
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
        rec.payment_in_window(session, line.recurring_id, day)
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


def merge_operation(
    session: Session,
    line: StatementLine,
    op: Operation,
    device_id: str,
    person_id: str | None,
) -> Operation:
    """Fusionne la ligne de relevé dans l'opération saisie à la main (ADR-052).

    Le relevé fait foi pour le montant (la ventilation suit, au prorata) et pour la date
    d'achat quand le libellé la donne ; l'opération garde le reste : ligne de budget, payeur,
    partage, libellé, note, pièces jointes, lien d'échéance. Sans compte, elle prend celui du
    relevé. La modification part aux téléphones à la synchro suivante.
    """
    spec = BY_NAME["operation"]
    data = spec.schema.model_validate(op).model_dump(mode="json", by_alias=True)
    amount = abs(line.amount)
    if (line.amount < 0) != (op.direction == "out"):
        raise DomainError("l'opération et la ligne du relevé ne sont pas dans le même sens")
    allocations = data["allocations"]
    if allocations and op.amount and amount != op.amount:
        scaled = [a["amount"] * amount // op.amount for a in allocations]
        largest = max(range(len(scaled)), key=lambda i: scaled[i])
        scaled[largest] += amount - sum(scaled)
        for alloc, value in zip(allocations, scaled, strict=True):
            alloc["amount"] = value
    data["amount"] = amount
    if (bought := purchase_day(line.label, line.day)) is not None:
        data["date"] = bought.isoformat()
    imp = session.get(StatementImport, line.import_id)
    if data.get("account_id") is None and imp is not None:
        data["account_id"] = imp.account_id
    apply(
        session,
        spec,
        op,
        op.id,
        spec.schema.model_validate(data),
        device_id=device_id,
        person_id=person_id,
    )
    if op.allocations and op.kind != "transfer":
        main = max(op.allocations, key=lambda a: a.amount)
        _learn(session, line.normalized, main.budget_line_id, device_id)
    return op


def pay_bill(
    session: Session,
    line: StatementLine,
    recurring_id: str | None,
    budget_line_id: str | None,
    device_id: str,
    person_id: str | None,
) -> Operation:
    """Fusionne la ligne avec une facture ou un abonnement : la ligne en est le paiement.

    L'opération créée est liée à la facture et prend sa ligne de budget (celle choisie à la
    revue pour une facture hors budget) et son partage ; elle remplace la dépense enregistrée
    d'office par le serveur pour cette période (ADR-048). Une facture déjà payée par une saisie
    sur la période est refusée comme doublon (ADR-050).
    """
    bill = session.get(Recurring, recurring_id or "")
    if bill is None or bill.deleted_at is not None:
        raise DomainError("facture ou abonnement introuvable")
    line.recurring_id = bill.id
    return create_operation(
        session,
        line,
        bill.budget_line_id or budget_line_id or line.suggested_line_id,
        bill.shared,
        device_id,
        person_id,
    )


def resolve(
    session: Session,
    line: StatementLine,
    action: str,
    *,
    operation_id: str | None = None,
    budget_line_id: str | None = None,
    shared: bool | None = None,
    recurring_id: str | None = None,
    device_id: str,
    person_id: str | None = None,
) -> StatementLine:
    if action == "bill":
        pay_bill(session, line, recurring_id, budget_line_id, device_id, person_id)
    elif action == "confirm":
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
        merge_operation(session, line, op, device_id, person_id)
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


@dataclass
class Choice:
    """Décision prise à la revue pour une ligne cochée (« Enregistrer »)."""

    line_id: str
    action: str
    operation_id: str | None = None
    budget_line_id: str | None = None
    shared: bool | None = None
    recurring_id: str | None = None


def resolve_many(
    session: Session,
    imp: StatementImport,
    choices: list[Choice],
    device_id: str,
    person_id: str | None = None,
) -> tuple[int, list[tuple[StatementLine | None, str]]]:
    """Applique d'un coup les décisions des lignes cochées : (enregistrées, refus).

    Chaque ligne passe dans son propre point de sauvegarde : une ligne refusée (opération
    déjà fusionnée, ligne de budget manquante…) est annulée seule, les autres sont gardées.
    """
    lines = {line.id: line for line in imp.lines}
    saved = 0
    refused: list[tuple[StatementLine | None, str]] = []
    for choice in choices:
        line = lines.get(choice.line_id)
        if line is None:
            refused.append((None, "ligne introuvable"))
            continue
        if line.status in LINKED and choice.action != "new":
            # page restée ouverte ou envoyée deux fois : ne pas créer l'opération une 2e fois
            refused.append((line, "ligne déjà enregistrée"))
            continue
        try:
            with session.begin_nested():
                resolve(
                    session,
                    line,
                    choice.action,
                    operation_id=choice.operation_id,
                    budget_line_id=choice.budget_line_id,
                    shared=choice.shared,
                    recurring_id=choice.recurring_id,
                    device_id=device_id,
                    person_id=person_id,
                )
            saved += 1
        except (DomainError, ValueError) as exc:  # ValueError : données refusées par le schéma
            session.refresh(line)
            refused.append((line, str(exc)))
    return saved, refused


def create_all(
    session: Session, imp: StatementImport, device_id: str, person_id: str | None = None
) -> int:
    """Crée en lot les opérations des lignes nouvelles qui ont une ligne suggérée.

    Remplacé à la revue par les cases à cocher (`resolve_many`) ; gardé pour les applis qui
    n'ont pas encore les cases à cocher.
    """
    count = 0
    for line in imp.lines:
        if line.status == "new" and line.suggested_line_id:
            try:
                create_operation(session, line, line.suggested_line_id, None, device_id, person_id)
                count += 1
            except DomainError:
                continue
    return count


def _proposal(op: Operation) -> dict[str, Any]:
    main = max(op.allocations, key=lambda a: a.amount) if op.allocations else None
    return {
        "id": op.id,
        "date": op.day.isoformat(),
        "origin": op.origin or op.note,
        "amount": op.amount,
        "budget_line_id": main.budget_line_id if main else None,
    }


def _bill_proposal(bill: Recurring, line: StatementLine) -> dict[str, Any]:
    due = bill_due(bill, operation_day(line.label, line.day))
    return {
        "id": bill.id,
        "name": bill.name,
        "kind": bill.kind,
        "amount": bill.amount,
        "estimated": bill.estimated,
        "due": due.isoformat() if due else None,
        "budget_line_id": bill.budget_line_id,
    }


def line_json(
    line: StatementLine,
    ops: dict[str, Operation] | None = None,
    bills: dict[str, Recurring] | None = None,
) -> dict[str, Any]:
    """`candidate_details` : les doublons proposés, dans l'ordre de `candidates` ;
    `bill_details` : les factures et abonnements proposés, dans l'ordre de `bill_candidates`."""
    ops, bills = ops or {}, bills or {}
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
        "candidate_details": [_proposal(ops[c]) for c in line.candidates if c in ops],
        "bill_candidates": line.bill_candidates,
        "bill_details": [
            _bill_proposal(bills[b], line) for b in line.bill_candidates if b in bills
        ],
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
        session = object_session(imp)
        ids = {c for line in imp.lines for c in line.candidates}
        ops = (
            {
                op.id: op
                for op in session.scalars(
                    select(Operation).where(Operation.id.in_(ids), Operation.deleted_at.is_(None))
                )
            }
            if session is not None and ids
            else {}
        )
        bill_ids = {b for line in imp.lines for b in line.bill_candidates}
        bills = (
            {
                r.id: r
                for r in session.scalars(
                    select(Recurring).where(
                        Recurring.id.in_(bill_ids), Recurring.deleted_at.is_(None)
                    )
                )
            }
            if session is not None and bill_ids
            else {}
        )
        out["lines"] = [line_json(x, ops, bills) for x in imp.lines]
    return out
