"""Tables d'Escarcelle (architecture.md § 3).

Montants en centimes entiers, toujours positifs : le sens d'une opération porte le signe
(ADR-016, ADR-028). Les objets synchronisés ne sont jamais effacés : `deleted_at` les marque
(suppression logique) pour que la suppression se propage aux téléphones.
"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy import text as sql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from escarcelle.db.base import Base, Synced, UTCDateTime, utcnow

HOUSEHOLD_ID = "00000000-0000-7000-8000-000000000001"


# ── Objets synchronisés ──────────────────────────────────────────────────────────────────
class Household(Synced, Base):
    """Paramètres globaux du foyer : une seule ligne, id = HOUSEHOLD_ID."""

    __tablename__ = "household"
    name: Mapped[str] = mapped_column(String(80), default="")
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    locale: Mapped[str] = mapped_column(String(8), default="fr")
    alert_threshold_pct: Mapped[int] = mapped_column(Integer, default=90)
    match_tolerance_days: Mapped[int] = mapped_column(Integer, default=3)
    goal_warning_days: Mapped[int] = mapped_column(Integer, default=14)
    # Règle de partage par défaut : {person_id: poids}. Vide = parts égales (ADR-024).
    default_split: Mapped[dict[str, int]] = mapped_column(JSON, default=dict)
    # Adresse annoncée aux téléphones (QR, /health) ; vide = adresse vue par le navigateur.
    public_url: Mapped[str | None] = mapped_column(String(200))
    # Mode « compte joint » (ADR-045) : les opérations d'un compte sans titulaire sont payées
    # par le pot commun et n'entrent pas dans l'équilibre entre personnes.
    joint_account_mode: Mapped[bool] = mapped_column(Boolean, default=False)


class Person(Synced, Base):
    __tablename__ = "person"
    # Un profil homeOS ne se lie qu'à une personne vivante (ADR-055) : les personnes
    # supprimées (suppression logique) libèrent le leur.
    __table_args__ = (
        Index(
            "uq_person_homeos_profile",
            "homeos_profile_id",
            unique=True,
            sqlite_where=sql("homeos_profile_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )
    name: Mapped[str] = mapped_column(String(80))
    color: Mapped[str | None] = mapped_column(String(16))
    position: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Profil homeOS (portail) de cette personne, ex. "thomas" ; nul = non lié.
    homeos_profile_id: Mapped[str | None] = mapped_column(String(32))


class Account(Synced, Base):
    __tablename__ = "account"
    name: Mapped[str] = mapped_column(String(80))
    bank: Mapped[str | None] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16), default="checking")
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("person.id"))  # None = joint
    iban_hint: Mapped[str | None] = mapped_column(String(16))
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    # Dernier recalage « Ajuster au solde de la banque » : solde donné par la banque à cette
    # date (centimes signés). Nuls = solde non suivi.
    balance_date: Mapped[date | None] = mapped_column(Date)
    balance_amount: Mapped[int | None] = mapped_column(Integer)


class BudgetLine(Synced, Base):
    __tablename__ = "budget_line"
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16), default="expense")  # expense | income
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("budget_line.id"))
    icon: Mapped[str | None] = mapped_column(String(40))
    color: Mapped[str | None] = mapped_column(String(16))
    position: Mapped[int] = mapped_column(Integer, default=0)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    # Clé de la ligne par défaut dont elle est issue (traduction), None si créée à la main.
    seed_key: Mapped[str | None] = mapped_column(String(40))


class BudgetLimit(Synced, Base):
    __tablename__ = "budget_limit"
    # budget_line_id None = limite globale ; person_id None = limite du foyer
    budget_line_id: Mapped[str | None] = mapped_column(ForeignKey("budget_line.id"))
    person_id: Mapped[str | None] = mapped_column(ForeignKey("person.id"))
    period: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer)
    starts_on: Mapped[date | None] = mapped_column(Date)
    ends_on: Mapped[date | None] = mapped_column(Date)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Operation(Synced, Base):
    """Opération (« transaction » dans les spécifications) : un agrégat avec ses ventilations
    et ses quotes-parts, synchronisé d'un bloc (ADR-032)."""

    __tablename__ = "operation"
    day: Mapped[date] = mapped_column("date", Date, index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    kind: Mapped[str] = mapped_column(String(16))  # expense | refund | income | transfer
    amount: Mapped[int] = mapped_column(Integer)
    origin: Mapped[str | None] = mapped_column(String(120))
    note: Mapped[str | None] = mapped_column(Text)
    account_id: Mapped[str | None] = mapped_column(ForeignKey("account.id"))
    paid_by: Mapped[str | None] = mapped_column(ForeignKey("person.id"))
    shared: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")
    recurring_id: Mapped[str | None] = mapped_column(ForeignKey("recurring.id"))
    # Virements (ADR-029)
    transfer_role: Mapped[str | None] = mapped_column(String(16))
    counterpart_account_id: Mapped[str | None] = mapped_column(ForeignKey("account.id"))
    counterpart_operation_id: Mapped[str | None] = mapped_column(String(36))
    topup_line_id: Mapped[str | None] = mapped_column(ForeignKey("budget_line.id"))
    topup_period: Mapped[str | None] = mapped_column(String(16))
    goal_id: Mapped[str | None] = mapped_column(ForeignKey("goal.id"))

    allocations: Mapped[list["OperationAllocation"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="OperationAllocation.position"
    )
    shares: Mapped[list["OperationShare"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="OperationShare.person_id"
    )


class OperationAllocation(Base):
    """Ventilation d'une opération sur une ligne de budget (ADR-018)."""

    __tablename__ = "operation_allocation"
    operation_id: Mapped[str] = mapped_column(
        ForeignKey("operation.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    budget_line_id: Mapped[str] = mapped_column(ForeignKey("budget_line.id"), index=True)
    amount: Mapped[int] = mapped_column(Integer)


class OperationShare(Base):
    """Poids d'une personne dans une opération partagée ; absent = règle du foyer."""

    __tablename__ = "operation_share"
    operation_id: Mapped[str] = mapped_column(
        ForeignKey("operation.id", ondelete="CASCADE"), primary_key=True
    )
    person_id: Mapped[str] = mapped_column(ForeignKey("person.id"), primary_key=True)
    weight: Mapped[int] = mapped_column(Integer)


class Recurring(Synced, Base):
    """Facture ou abonnement (ADR-019)."""

    __tablename__ = "recurring"
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16), default="bill")  # bill | subscription
    icon: Mapped[str | None] = mapped_column(String(40))
    amount: Mapped[int] = mapped_column(Integer)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    frequency: Mapped[str] = mapped_column(String(16), default="monthly")
    anchor_date: Mapped[date] = mapped_column(Date)  # première échéance
    end_date: Mapped[date | None] = mapped_column(Date)
    account_id: Mapped[str | None] = mapped_column(ForeignKey("account.id"))
    budget_line_id: Mapped[str | None] = mapped_column(ForeignKey("budget_line.id"))
    paid_by: Mapped[str | None] = mapped_column(ForeignKey("person.id"))
    shared: Mapped[bool] = mapped_column(Boolean, default=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Goal(Synced, Base):
    __tablename__ = "goal"
    name: Mapped[str] = mapped_column(String(80))
    icon: Mapped[str | None] = mapped_column(String(40))
    target: Mapped[int] = mapped_column(Integer)
    deadline: Mapped[date | None] = mapped_column(Date)
    person_id: Mapped[str | None] = mapped_column(ForeignKey("person.id"))  # None = partagé
    note: Mapped[str | None] = mapped_column(Text)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)


class GoalEntry(Synced, Base):
    """Versement (positif) ou retrait (négatif) ; le « déjà épargné » est le premier."""

    __tablename__ = "goal_entry"
    goal_id: Mapped[str] = mapped_column(ForeignKey("goal.id"), index=True)
    day: Mapped[date] = mapped_column("date", Date)
    amount: Mapped[int] = mapped_column(Integer)
    person_id: Mapped[str | None] = mapped_column(ForeignKey("person.id"))
    note: Mapped[str | None] = mapped_column(String(200))


class Settlement(Synced, Base):
    """Remboursement entre personnes (« solder »)."""

    __tablename__ = "settlement"
    from_person_id: Mapped[str] = mapped_column(ForeignKey("person.id"))
    to_person_id: Mapped[str] = mapped_column(ForeignKey("person.id"))
    amount: Mapped[int] = mapped_column(Integer)
    day: Mapped[date] = mapped_column("date", Date)
    note: Mapped[str | None] = mapped_column(String(200))


class Attachment(Synced, Base):
    """Métadonnées d'une pièce jointe ; le fichier est dans data/attachments/<id>."""

    __tablename__ = "attachment"
    operation_id: Mapped[str | None] = mapped_column(ForeignKey("operation.id"), index=True)
    mime: Mapped[str] = mapped_column(String(64))
    size: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    original_name: Mapped[str | None] = mapped_column(String(200))
    has_file: Mapped[bool] = mapped_column(Boolean, default=False)


class MerchantRule(Synced, Base):
    """Apprentissage : libellé normalisé → ligne de budget suggérée."""

    __tablename__ = "merchant_rule"
    pattern: Mapped[str] = mapped_column(String(120), index=True)
    budget_line_id: Mapped[str] = mapped_column(ForeignKey("budget_line.id"))
    hits: Mapped[int] = mapped_column(Integer, default=0)


# ── Objets propres au serveur (non synchronisés) ─────────────────────────────────────────
class Device(Base):
    """Téléphone appairé ; le jeton n'est conservé que haché (ADR-009)."""

    __tablename__ = "device"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    platform: Mapped[str | None] = mapped_column(String(40))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    person_id: Mapped[str | None] = mapped_column(ForeignKey("person.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Version de l'appli, envoyée par le téléphone dans l'en-tête X-Escarcelle-App (ADR-047).
    app_version_code: Mapped[int | None] = mapped_column(Integer)
    app_version_name: Mapped[str | None] = mapped_column(String(40))


class PairingCode(Base):
    """Code d'appairage à 6 chiffres : 10 minutes, usage unique, 5 erreurs au plus."""

    __tablename__ = "pairing_code"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    failures: Mapped[int] = mapped_column(Integer, default=0)


class SyncConflict(Base):
    """Modification écartée par la règle « la dernière gagne », visible dans le dashboard."""

    __tablename__ = "sync_conflict"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    entity: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[str] = mapped_column(String(36))
    losing_device_id: Mapped[str | None] = mapped_column(String(36))
    losing_updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    winning_device_id: Mapped[str | None] = mapped_column(String(36))
    winning_updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    losing_data: Mapped[dict[str, Any] | None] = mapped_column(JSON)


# ── Relevés de compte (S-05, phase 7) : propres au serveur, consultés par l'API ─────────
class StatementImport(Base):
    """Un fichier de relevé importé pour un compte."""

    __tablename__ = "statement_import"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    account_id: Mapped[str | None] = mapped_column(ForeignKey("account.id"))
    filename: Mapped[str] = mapped_column(String(200))
    format: Mapped[str] = mapped_column(String(8))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    line_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    created_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["StatementLine"]] = relationship(
        cascade="all, delete-orphan", order_by="StatementLine.position", lazy="selectin"
    )


class StatementLine(Base):
    """Ligne d'un relevé et son état de rapprochement.

    statut : matched (fusionnée dans une opération saisie, après confirmation), to_confirm
    (doublon probable : `candidates`, la plus probable en tête — ADR-052), new (à créer),
    created (opération créée depuis la ligne), personal (hors budget), ignored.
    `bill_candidates` : factures et abonnements non payés que la ligne pourrait régler.
    """

    __tablename__ = "statement_line"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    import_id: Mapped[str] = mapped_column(
        ForeignKey("statement_import.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer)
    day: Mapped[date] = mapped_column("date", Date)
    label: Mapped[str] = mapped_column(String(300))
    normalized: Mapped[str] = mapped_column(String(300))
    amount: Mapped[int] = mapped_column(Integer)  # signé : débit < 0, crédit > 0
    bank_ref: Mapped[str | None] = mapped_column(String(80))
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16))
    operation_id: Mapped[str | None] = mapped_column(String(36), index=True)
    candidates: Mapped[list[str]] = mapped_column(JSON, default=list)
    bill_candidates: Mapped[list[str]] = mapped_column(JSON, default=list)
    suggested_line_id: Mapped[str | None] = mapped_column(String(36))
    recurring_id: Mapped[str | None] = mapped_column(String(36))
    score: Mapped[int] = mapped_column(Integer, default=0)


# ── Passerelle agents homeOS (S-06, S-07, phase 8) ───────────────────────────────────────
class AgentKey(Base):
    """Clé d'API d'un agent ; seule son empreinte est conservée."""

    __tablename__ = "agent_key"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class AgentMessage(Base):
    """Message reçu d'un agent (in) ou émis par le serveur (out : réponse ou événement).

    `seq` croît à chaque message : c'est le curseur de lecture des agents.
    """

    __tablename__ = "agent_message"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True)
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    kind: Mapped[str] = mapped_column(String(16))  # intent | text | response | event
    source: Mapped[str | None] = mapped_column(String(80))
    intent: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str | None] = mapped_column(String(24))
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    text: Mapped[str | None] = mapped_column(Text)
    correlation_id: Mapped[str | None] = mapped_column(String(80), index=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(64))
    event_key: Mapped[str | None] = mapped_column(String(120), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
