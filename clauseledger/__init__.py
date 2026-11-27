"""ClauseLedger — audit invoices against the contract that governs them.

The gap this fills: contract tools store contracts and remind you about renewal
dates but never look at an invoice; AP automation reads invoices and matches
them to purchase orders but never reads the contract. Recovery-audit firms do
join the two, retroactively, for a quarter to a half of whatever they find.

This package joins the clause to the ledger, continuously, and shows its
working so a finding can be checked rather than trusted.
"""

from .engine import audit, audit_many, portfolio_summary
from .extract import (
    LLMExtractor,
    PatternExtractor,
    TermSheet,
    build_contract,
    parse_clauses,
)
from .models import (
    AuditReport,
    Clause,
    Contract,
    Direction,
    Finding,
    Invoice,
    InvoiceLine,
    LineKind,
    Obligation,
    ObligationKind,
    Severity,
)

__version__ = "0.1.0"

__all__ = [
    "audit",
    "audit_many",
    "portfolio_summary",
    "build_contract",
    "parse_clauses",
    "PatternExtractor",
    "LLMExtractor",
    "TermSheet",
    "AuditReport",
    "Clause",
    "Contract",
    "Direction",
    "Finding",
    "Invoice",
    "InvoiceLine",
    "LineKind",
    "Obligation",
    "ObligationKind",
    "Severity",
    "__version__",
]
