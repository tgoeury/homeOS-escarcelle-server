"""Schémas des objets échangés (API REST et synchronisation).

Un seul schéma par type d'objet : la synchro et le CRUD appliquent exactement les mêmes
règles de validation. Montants en centimes, dates ISO, horodatages UTC.
"""

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from escarcelle.domain.budget import Direction, Kind, TransferRole
from escarcelle.domain.periods import PeriodType

Id = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        to_lower=True,
    ),
]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
Color = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
Icon = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]{1,40}$")]
# Identifiant d'un profil homeOS (portail), ex. "thomas".
ProfileId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
Cents = Annotated[int, Field(ge=0, le=10**12)]
PositiveCents = Annotated[int, Field(gt=0, le=10**12)]
SignedCents = Annotated[int, Field(ge=-(10**12), le=10**12)]
Weight = Annotated[int, Field(ge=0, le=10_000)]


class Data(BaseModel):
    """Champs modifiables d'un objet ; les métadonnées de synchro sont ajoutées à part."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, from_attributes=True)


class HouseholdData(Data):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")] = "EUR"
    locale: Annotated[str, StringConstraints(pattern=r"^[a-z]{2}$")] = "fr"
    alert_threshold_pct: Annotated[int, Field(ge=1, le=100)] = 90
    match_tolerance_days: Annotated[int, Field(ge=0, le=15)] = 3
    goal_warning_days: Annotated[int, Field(ge=0, le=90)] = 14
    default_split: dict[Id, Weight] = Field(default_factory=dict)
    public_url: Annotated[str, StringConstraints(pattern=r"^https?://\S+$")] | None = None
    joint_account_mode: bool = False


class PersonData(Data):
    name: Name
    color: Color | None = None
    position: int = 0
    active: bool = True
    # Profil homeOS lié (ADR-055) ; un profil ne se lie qu'à une personne.
    homeos_profile_id: ProfileId | None = None


class AccountData(Data):
    name: Name
    bank: Short | None = None
    kind: Literal["checking", "savings", "card", "other"] = "checking"
    owner_id: Id | None = None
    iban_hint: Annotated[str, StringConstraints(max_length=16)] | None = None
    archived: bool = False
    balance_date: date | None = None
    balance_amount: SignedCents | None = None


class BudgetLineData(Data):
    name: Name
    kind: Literal["expense", "income"] = "expense"
    parent_id: Id | None = None
    icon: Icon | None = None
    color: Color | None = None
    position: int = 0
    archived: bool = False
    seed_key: Annotated[str, StringConstraints(max_length=40)] | None = None


class BudgetLimitData(Data):
    budget_line_id: Id | None = None
    person_id: Id | None = None
    period: PeriodType
    amount: Cents
    starts_on: date | None = None
    ends_on: date | None = None
    active: bool = True

    @model_validator(mode="after")
    def _custom_dates(self) -> Self:
        if self.period is PeriodType.CUSTOM:
            if self.starts_on is None or self.ends_on is None:
                raise ValueError("une période personnalisée demande starts_on et ends_on")
            if self.ends_on < self.starts_on:
                raise ValueError("ends_on précède starts_on")
        return self


class AllocationData(Data):
    budget_line_id: Id
    amount: PositiveCents


class ShareData(Data):
    person_id: Id
    weight: Weight


class OperationData(Data):
    """Opération et son agrégat (ventilations, quotes-parts) — ADR-028, ADR-029, ADR-032."""

    day: date = Field(alias="date")
    direction: Direction
    kind: Kind
    amount: PositiveCents
    origin: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    note: Annotated[str, StringConstraints(max_length=2000)] | None = None
    account_id: Id | None = None
    paid_by: Id | None = None
    shared: bool = True
    source: Literal["manual", "ocr", "import", "recurring", "agent"] = "manual"
    recurring_id: Id | None = None
    transfer_role: TransferRole | None = None
    counterpart_account_id: Id | None = None
    counterpart_operation_id: Id | None = None
    topup_line_id: Id | None = None
    topup_period: PeriodType | None = None
    goal_id: Id | None = None
    allocations: list[AllocationData] = Field(default_factory=list, max_length=50)
    shares: list[ShareData] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _coherence(self) -> Self:
        expected = {
            Kind.EXPENSE: {Direction.OUT},
            Kind.REFUND: {Direction.IN},
            Kind.INCOME: {Direction.IN},
            Kind.TRANSFER: {Direction.IN, Direction.OUT},
        }[self.kind]
        if self.direction not in expected:
            raise ValueError(f"sens {self.direction} incompatible avec la nature {self.kind}")

        if self.kind in (Kind.EXPENSE, Kind.REFUND) and not self.allocations:
            raise ValueError("une dépense ou un remboursement doit viser une ligne de budget")
        if self.kind is Kind.TRANSFER and self.allocations:
            raise ValueError("un virement ne se ventile pas sur des lignes de budget")
        if self.allocations and sum(a.amount for a in self.allocations) != self.amount:
            raise ValueError("la somme des ventilations doit égaler le montant")
        if len({a.budget_line_id for a in self.allocations}) != len(self.allocations):
            raise ValueError("une ligne de budget apparaît deux fois dans la ventilation")

        if self.shares:
            if not self.shared:
                raise ValueError("des quotes-parts n'ont de sens que pour une opération partagée")
            if not any(s.weight > 0 for s in self.shares):
                raise ValueError("au moins une quote-part doit être positive")
            if len({s.person_id for s in self.shares}) != len(self.shares):
                raise ValueError("une personne apparaît deux fois dans les quotes-parts")

        self._check_transfer()
        return self

    def _check_transfer(self) -> None:
        role = self.transfer_role
        if self.kind is not Kind.TRANSFER:
            if role or self.topup_line_id or self.topup_period or self.goal_id:
                raise ValueError("rôle de virement sur une opération qui n'est pas un virement")
            return
        allowed = (
            {TransferRole.INCOME, TransferRole.TOPUP, TransferRole.NEUTRAL}
            if self.direction is Direction.IN
            else {TransferRole.NEUTRAL, TransferRole.GOAL}
        )
        if role not in allowed:
            raise ValueError(f"rôle {role} impossible pour un virement {self.direction}")
        if role is TransferRole.TOPUP:
            if self.topup_period is None or self.topup_period is PeriodType.CUSTOM:
                raise ValueError("une rallonge vise une période semaine, mois, trimestre ou année")
        elif self.topup_line_id or self.topup_period:
            raise ValueError("cible de rallonge sur un virement qui n'est pas une rallonge")
        if (role is TransferRole.GOAL) != (self.goal_id is not None):
            raise ValueError("un virement vers un objectif doit (et seul lui peut) viser goal_id")


class RecurringData(Data):
    name: Name
    kind: Literal["bill", "subscription"] = "bill"
    icon: Icon | None = None
    amount: PositiveCents
    estimated: bool = False
    frequency: Literal["weekly", "monthly", "quarterly", "yearly"] = "monthly"
    anchor_date: date
    end_date: date | None = None
    account_id: Id | None = None
    budget_line_id: Id | None = None
    paid_by: Id | None = None
    shared: bool = True
    active: bool = True


class GoalData(Data):
    name: Name
    icon: Icon | None = None
    target: PositiveCents
    deadline: date | None = None
    person_id: Id | None = None
    note: Annotated[str, StringConstraints(max_length=2000)] | None = None
    archived: bool = False


class GoalEntryData(Data):
    goal_id: Id
    day: date = Field(alias="date")
    amount: Annotated[int, Field(ge=-(10**12), le=10**12)]
    person_id: Id | None = None
    note: Short | None = None

    @model_validator(mode="after")
    def _non_zero(self) -> Self:
        if self.amount == 0:
            raise ValueError("un versement nul n'a pas de sens")
        return self


class SettlementData(Data):
    from_person_id: Id
    to_person_id: Id
    amount: PositiveCents
    day: date = Field(alias="date")
    note: Short | None = None

    @model_validator(mode="after")
    def _two_persons(self) -> Self:
        if self.from_person_id == self.to_person_id:
            raise ValueError("un remboursement relie deux personnes différentes")
        return self


ALLOWED_MIME = ("image/jpeg", "image/png", "image/webp", "application/pdf")


class AttachmentData(Data):
    operation_id: Id | None = None
    mime: Literal["image/jpeg", "image/png", "image/webp", "application/pdf"]
    original_name: Short | None = None


class MerchantRuleData(Data):
    pattern: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    budget_line_id: Id
    hits: Annotated[int, Field(ge=0)] = 0
