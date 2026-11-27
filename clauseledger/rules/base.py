"""Rule framework.

A *rule* is a pure function from (contract, invoices) to findings. Rules never
mutate their inputs and never talk to the network, which is what makes the
audit reproducible — the same documents always yield the same dispute pack.

Every rule declares:

``consumes``
    The obligation kind it needs. ``None`` marks a *hygiene* rule that checks
    arithmetic or document integrity and so needs no contract term at all.

``dimension``
    The axis of money the rule measures. Two findings on the same invoice lines
    along the same dimension are competing claims for one pound of flesh, so
    :mod:`clauseledger.engine` keeps the largest and demotes the rest instead of
    summing them into a number no vendor would accept.
"""

from __future__ import annotations

import datetime as _dt
import re
from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Any, Iterable, Iterator

from ..models import (
    Contract,
    Finding,
    Invoice,
    InvoiceLine,
    LineKind,
    Obligation,
    ObligationKind,
    money,
)

_REGISTRY: list[type["Rule"]] = []


def register(cls: type["Rule"]) -> type["Rule"]:
    """Class decorator adding a rule to the default audit set."""
    _REGISTRY.append(cls)
    return cls


def all_rules() -> list["Rule"]:
    """Instantiate every registered rule, in declaration order."""
    return [cls() for cls in _REGISTRY]


class RuleContext:
    """Everything a rule is allowed to see."""

    def __init__(
        self,
        contract: Contract,
        invoices: Iterable[Invoice],
        *,
        today: _dt.date | None = None,
    ) -> None:
        self.contract = contract
        self.invoices: list[Invoice] = sorted(invoices, key=lambda i: (i.issue_date, i.number))
        self.today = today or _dt.date.today()

    @property
    def currency(self) -> str:
        return self.contract.currency

    def obligations(self, kind: ObligationKind) -> list[Obligation]:
        return self.contract.of_kind(kind)

    def priced_lines(self, invoice: Invoice) -> list[InvoiceLine]:
        """Lines that represent goods or services actually rendered."""
        return invoice.of_kind(LineKind.GOODS, LineKind.SERVICE)

    def citation(self, obligation: Obligation) -> str:
        return self.contract.citation(obligation.clause_section)

    def finding(
        self,
        *,
        rule_id: str,
        title: str,
        explanation: str,
        invoice: Invoice | None = None,
        obligation: Obligation | None = None,
        **kw: Any,
    ) -> Finding:
        """Build a finding pre-filled with the provenance a dispute needs."""
        data: dict[str, Any] = {
            "rule_id": rule_id,
            "title": title,
            "explanation": explanation,
            "contract_id": self.contract.id,
            "currency": self.currency,
        }
        if obligation is not None:
            data.update(
                obligation_id=obligation.id,
                clause_section=obligation.clause_section,
                clause_citation=self.citation(obligation),
                source_quote=obligation.source_quote,
                confidence=obligation.confidence,
            )
        if invoice is not None:
            data.update(invoice_id=invoice.id, invoice_number=invoice.number)
        data.update(kw)
        return Finding(**data)


class Rule(ABC):
    """Base class for all checks."""

    id: str = "rule"
    title: str = ""
    consumes: ObligationKind | None = None
    dimension: str = ""

    #: True when a finding from this rule disputes an entire invoice rather than
    #: particular lines. Everything else found on that invoice is then already
    #: inside the claim, and the engine stops it being added a second time.
    claims_whole_invoice: bool = False

    def applicable(self, ctx: RuleContext) -> bool:
        """Whether this rule has the inputs it needs."""
        if not ctx.invoices:
            return False
        if self.consumes is None:
            return True
        return bool(ctx.obligations(self.consumes))

    def skip_reason(self, ctx: RuleContext) -> str:
        if not ctx.invoices:
            return f"{self.id}: no invoices supplied"
        return (
            f"{self.id}: contract has no "
            f"{self.consumes.value if self.consumes else 'required'} clause"
        )

    @abstractmethod
    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        """Yield findings. Must not raise for ordinary bad data."""


# --------------------------------------------------------------------------- #
# matching helpers
# --------------------------------------------------------------------------- #

def matches_line(params: dict[str, Any], line: InvoiceLine) -> bool:
    """Does an obligation's item selector match this invoice line?

    A selector may use ``sku`` (exact, case-insensitive), ``description_match``
    (case-insensitive substring) or ``description_regex``. An obligation with no
    selector at all applies to every line — that is how a blanket clause such as
    "no charge shall exceed the agreed rate card" is represented.
    """
    sku = params.get("sku")
    match = params.get("description_match")
    regex = params.get("description_regex")

    if not any((sku, match, regex)):
        return True

    if sku:
        if line.sku and str(sku).strip().lower() == line.sku.strip().lower():
            return True
    if match and str(match).strip().lower() in line.description.lower():
        return True
    if regex and re.search(str(regex), line.description, re.IGNORECASE):
        return True
    return False


def item_key(line: InvoiceLine) -> str:
    """Stable identity for 'the same thing' across invoices."""
    if line.sku:
        return "sku:" + line.sku.strip().lower()
    normalised = re.sub(r"\s+", " ", line.description.strip().lower())
    return "desc:" + normalised


def surcharge_code(line: InvoiceLine) -> str:
    """Best-effort surcharge code for a line."""
    code = line.meta.get("surcharge_code") or line.meta.get("code")
    if code:
        return str(code).strip().upper()
    return re.sub(r"[^A-Z ]", "", line.description.upper()).strip()


def dec(value: Any, default: str = "0") -> Decimal:
    """Parse anything money-ish into a Decimal, tolerating ``1,250.00`` and ``8.2%``."""
    if value is None:
        return Decimal(default)
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    text = str(value).strip().replace(",", "").replace("%", "").replace("$", "")
    if not text:
        return Decimal(default)
    try:
        return Decimal(text)
    except Exception:
        return Decimal(default)


def pct_of(base: Decimal, percent: Decimal) -> Decimal:
    return money(base * percent / Decimal("100"))


def in_window(day: _dt.date, start: _dt.date | None, end: _dt.date | None) -> bool:
    if start and day < start:
        return False
    if end and day > end:
        return False
    return True
