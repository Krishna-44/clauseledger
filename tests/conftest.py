"""Shared fixtures.

Every test fixes ``today`` and builds its own documents. Nothing reads the
sample files except the tests that are explicitly about them, so a change to
the samples cannot quietly rewrite what the rules are asserted to do.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal

import pytest

from clauseledger.models import (
    Clause,
    Contract,
    Invoice,
    InvoiceLine,
    LineKind,
    Obligation,
    ObligationKind,
)

TODAY = _dt.date(2026, 6, 30)


def ob(kind: ObligationKind, section: str = "4.2", **params) -> Obligation:
    """Build an obligation, lifting valid_from/valid_to out of the params."""
    valid_from = params.pop("valid_from", None)
    valid_to = params.pop("valid_to", None)
    confidence = params.pop("confidence", Decimal("1.0"))
    return Obligation(
        id=f"ob-{kind.value}-{section}",
        kind=kind,
        clause_section=section,
        source_quote=f"test clause {section}",
        params=params,
        valid_from=valid_from,
        valid_to=valid_to,
        confidence=confidence,
    )


def line(
    line_id: str,
    description: str,
    *,
    kind: LineKind = LineKind.SERVICE,
    qty: str = "1",
    unit_price: str = "0",
    amount: str | None = None,
    sku: str | None = None,
    uom: str | None = None,
    **meta,
) -> InvoiceLine:
    if amount is None:
        amount = str(Decimal(qty) * Decimal(unit_price))
    return InvoiceLine(
        id=line_id,
        description=description,
        kind=kind,
        qty=qty,
        unit_price=unit_price,
        amount=amount,
        sku=sku,
        uom=uom,
        meta=meta,
    )


def invoice(
    number: str,
    *lines: InvoiceLine,
    issue_date: _dt.date | None = None,
    vendor: str = "Test Vendor Ltd",
    paid_date: _dt.date | None = None,
    stated_total: str | None = None,
    metrics: dict | None = None,
    period: tuple[_dt.date, _dt.date] | None = None,
) -> Invoice:
    return Invoice(
        id=f"inv-{number}",
        vendor=vendor,
        number=number,
        issue_date=issue_date or _dt.date(2026, 3, 1),
        currency="USD",
        lines=list(lines),
        paid_date=paid_date,
        stated_total=stated_total,
        metrics=metrics or {},
        period_start=period[0] if period else None,
        period_end=period[1] if period else None,
    )


def contract(*obligations: Obligation, **kw) -> Contract:
    sections = {o.clause_section for o in obligations} or {"4.2"}
    return Contract(
        id=kw.pop("id", "C-1"),
        counterparty=kw.pop("counterparty", "Test Vendor Ltd"),
        currency=kw.pop("currency", "USD"),
        effective_from=kw.pop("effective_from", _dt.date(2026, 1, 1)),
        effective_to=kw.pop("effective_to", _dt.date(2026, 12, 31)),
        auto_renews=kw.pop("auto_renews", False),
        clauses=[
            Clause(section=s, heading=f"Clause {s}", text=f"Clause {s} body")
            for s in sorted(sections)
        ],
        obligations=list(obligations),
        **kw,
    )


@pytest.fixture
def today() -> _dt.date:
    return TODAY
