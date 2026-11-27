"""Core domain model for ClauseLedger.

Money is always ``Decimal``. A billing auditor that accumulates float error
is an auditor nobody can take to a vendor, so every monetary quantity in this
package is a ``Decimal`` quantised to ``MONEY_PLACES``.
"""

from __future__ import annotations

import datetime as _dt
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

MONEY_PLACES = Decimal("0.01")
PCT_PLACES = Decimal("0.0001")


def money(value: Any) -> Decimal:
    """Coerce ``value`` to a money ``Decimal`` rounded half-up to 2dp."""
    if isinstance(value, float):
        value = repr(value)
    return Decimal(str(value)).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def pct(value: Any) -> Decimal:
    """Coerce ``value`` to a percentage ``Decimal`` (``5`` means five percent)."""
    if isinstance(value, float):
        value = repr(value)
    return Decimal(str(value)).quantize(PCT_PLACES, rounding=ROUND_HALF_UP)


Money = Annotated[Decimal, Field()]


class Base(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# --------------------------------------------------------------------------- #
# Obligations: the machine-checkable form of a contract clause
# --------------------------------------------------------------------------- #

class ObligationKind(str, Enum):
    """What kind of promise a clause encodes.

    Each kind is consumed by exactly one rule in :mod:`clauseledger.rules`.
    """

    RATE_CAP = "rate_cap"
    ESCALATOR_CAP = "escalator_cap"
    SURCHARGE_ALLOWED = "surcharge_allowed"
    VOLUME_REBATE = "volume_rebate"
    MIN_COMMITMENT = "min_commitment"
    SLA_CREDIT = "sla_credit"
    PAYMENT_DISCOUNT = "payment_discount"
    NOTICE_PERIOD = "notice_period"
    UOM_BASIS = "uom_basis"
    TAX_RATE = "tax_rate"
    PRICE_FREEZE = "price_freeze"


class Clause(Base):
    """A located chunk of contract prose."""

    section: str
    heading: str = ""
    text: str
    page: int | None = None

    def citation(self) -> str:
        head = f" {self.heading}" if self.heading else ""
        page = f", p.{self.page}" if self.page is not None else ""
        return f"§{self.section}{head}{page}"


class Obligation(Base):
    """A contract term reduced to parameters a rule can evaluate.

    ``params`` is deliberately a loose mapping: each rule validates the keys it
    needs via :meth:`require`. That keeps the extraction layer free to emit
    partial obligations (which are reported as low confidence) instead of
    throwing away a clause it only half-understood.
    """

    id: str
    kind: ObligationKind
    clause_section: str
    source_quote: str
    params: dict[str, Any] = Field(default_factory=dict)
    valid_from: _dt.date | None = None
    valid_to: _dt.date | None = None
    confidence: Decimal = Decimal("1.0")
    note: str = ""

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v: Any) -> Decimal:
        return Decimal(str(v))

    def require(self, *keys: str) -> tuple[Any, ...]:
        """Return ``params`` values for ``keys``, raising if any is missing."""
        missing = [k for k in keys if self.params.get(k) is None]
        if missing:
            raise MissingObligationParams(self, missing)
        return tuple(self.params[k] for k in keys)

    def active_on(self, when: _dt.date) -> bool:
        if self.valid_from and when < self.valid_from:
            return False
        if self.valid_to and when > self.valid_to:
            return False
        return True


class MissingObligationParams(ValueError):
    def __init__(self, obligation: Obligation, missing: list[str]) -> None:
        self.obligation = obligation
        self.missing = missing
        super().__init__(
            f"obligation {obligation.id} ({obligation.kind.value}) "
            f"is missing params: {', '.join(missing)}"
        )


class Contract(Base):
    id: str
    counterparty: str
    title: str = ""
    currency: str = "USD"
    effective_from: _dt.date | None = None
    effective_to: _dt.date | None = None
    auto_renews: bool = False
    clauses: list[Clause] = Field(default_factory=list)
    obligations: list[Obligation] = Field(default_factory=list)
    source_path: str | None = None

    def clause(self, section: str) -> Clause | None:
        return next((c for c in self.clauses if c.section == section), None)

    def citation(self, section: str) -> str:
        c = self.clause(section)
        return c.citation() if c else f"§{section}"

    def of_kind(self, kind: ObligationKind) -> list[Obligation]:
        return [o for o in self.obligations if o.kind == kind]


# --------------------------------------------------------------------------- #
# Invoices: the facts to check the obligations against
# --------------------------------------------------------------------------- #

class LineKind(str, Enum):
    GOODS = "goods"
    SERVICE = "service"
    SURCHARGE = "surcharge"
    FREIGHT = "freight"
    TAX = "tax"
    CREDIT = "credit"
    DISCOUNT = "discount"


class InvoiceLine(Base):
    id: str
    description: str
    kind: LineKind = LineKind.GOODS
    sku: str | None = None
    qty: Decimal = Decimal("1")
    uom: str | None = None
    unit_price: Decimal = Decimal("0")
    amount: Decimal = Decimal("0")
    #: free-form tags the extractor attaches, e.g. ``{"surcharge_code": "FUEL"}``
    meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("qty", "unit_price", "amount", mode="before")
    @classmethod
    def _dec(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            v = repr(v)
        return Decimal(str(v))

    def expected_amount(self) -> Decimal:
        return money(self.qty * self.unit_price)


class Invoice(Base):
    id: str
    vendor: str
    number: str
    issue_date: _dt.date
    currency: str = "USD"
    period_start: _dt.date | None = None
    period_end: _dt.date | None = None
    lines: list[InvoiceLine] = Field(default_factory=list)
    stated_total: Decimal | None = None
    paid_date: _dt.date | None = None
    #: observed service metrics for SLA checks, e.g. ``{"uptime_pct": "99.1"}``
    metrics: dict[str, Any] = Field(default_factory=dict)
    source_path: str | None = None

    @field_validator("stated_total", mode="before")
    @classmethod
    def _dec(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, float):
            v = repr(v)
        return Decimal(str(v))

    def line(self, line_id: str) -> InvoiceLine | None:
        return next((ln for ln in self.lines if ln.id == line_id), None)

    def of_kind(self, *kinds: LineKind) -> list[InvoiceLine]:
        return [ln for ln in self.lines if ln.kind in kinds]

    def subtotal(self, *, exclude: tuple[LineKind, ...] = (LineKind.TAX,)) -> Decimal:
        return money(sum((ln.amount for ln in self.lines if ln.kind not in exclude), Decimal("0")))

    def computed_total(self) -> Decimal:
        return money(sum((ln.amount for ln in self.lines), Decimal("0")))

    def covers(self) -> tuple[_dt.date, _dt.date]:
        start = self.period_start or self.issue_date
        end = self.period_end or self.issue_date
        return start, end


# --------------------------------------------------------------------------- #
# Findings: the output
# --------------------------------------------------------------------------- #

class Severity(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"

    @property
    def rank(self) -> int:
        return {"high": 0, "medium": 1, "low": 2, "info": 3}[self.value]


class Direction(str, Enum):
    """Which way the money moves if the finding is upheld."""

    RECOVERABLE = "recoverable"   # vendor owes us
    EXPOSURE = "exposure"         # we owe, or will owe
    INFORMATIONAL = "informational"


class Finding(Base):
    rule_id: str
    title: str
    severity: Severity
    direction: Direction = Direction.RECOVERABLE
    explanation: str
    recommended_action: str = ""
    contract_id: str | None = None
    clause_section: str | None = None
    clause_citation: str | None = None
    source_quote: str | None = None
    obligation_id: str | None = None
    invoice_id: str | None = None
    invoice_number: str | None = None
    line_ids: list[str] = Field(default_factory=list)
    amount_at_risk: Decimal = Decimal("0")
    currency: str = "USD"
    confidence: Decimal = Decimal("1.0")
    evidence: dict[str, Any] = Field(default_factory=dict)

    @field_validator("amount_at_risk", "confidence", mode="before")
    @classmethod
    def _dec(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            v = repr(v)
        return Decimal(str(v))

    @property
    def weighted_amount(self) -> Decimal:
        """Amount discounted by confidence — what to forecast, not what to claim."""
        return money(self.amount_at_risk * self.confidence)

    def sort_key(self) -> tuple[int, Decimal]:
        return (self.severity.rank, -self.amount_at_risk)


class AuditReport(Base):
    contract_id: str
    counterparty: str
    currency: str = "USD"
    generated_at: _dt.datetime = Field(default_factory=lambda: _dt.datetime.now(_dt.timezone.utc))
    invoices_examined: int = 0
    obligations_checked: int = 0
    rules_run: list[str] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)

    @property
    def recoverable(self) -> Decimal:
        return money(sum(
            (f.amount_at_risk for f in self.findings if f.direction is Direction.RECOVERABLE),
            Decimal("0"),
        ))

    @property
    def exposure(self) -> Decimal:
        return money(sum(
            (f.amount_at_risk for f in self.findings if f.direction is Direction.EXPOSURE),
            Decimal("0"),
        ))

    @property
    def weighted_recoverable(self) -> Decimal:
        return money(sum(
            (f.weighted_amount for f in self.findings if f.direction is Direction.RECOVERABLE),
            Decimal("0"),
        ))

    def by_severity(self, severity: Severity) -> list[Finding]:
        return [f for f in self.findings if f.severity is severity]

    def sorted_findings(self) -> list[Finding]:
        return sorted(self.findings, key=lambda f: f.sort_key())
