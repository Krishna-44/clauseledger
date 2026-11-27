"""Rules about what a unit may cost: rate cards, escalators, price freezes."""

from __future__ import annotations

from decimal import Decimal
from typing import Iterator

from ..models import Direction, Finding, ObligationKind, Severity, money
from .base import (
    Rule,
    RuleContext,
    dec,
    item_key,
    matches_line,
    register,
)


@register
class RateCapRule(Rule):
    """Billed unit price above the contracted ceiling.

    The single most common form of leakage, and the easiest to prove: the rate
    card says one number, the invoice says a larger one.
    """

    id = "rate_cap"
    title = "Unit price above contracted rate"
    consumes = ObligationKind.RATE_CAP
    dimension = "unit_price_excess"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                (cap_raw,) = ob.require("max_unit_price")
            except ValueError:
                continue
            cap = dec(cap_raw)
            if cap <= 0:
                continue

            for inv in ctx.invoices:
                if not ob.active_on(inv.issue_date):
                    continue
                for line in ctx.priced_lines(inv):
                    if not matches_line(ob.params, line):
                        continue
                    if line.unit_price <= cap:
                        continue
                    over = line.unit_price - cap
                    amount = money(over * line.qty)
                    if amount <= 0:
                        continue
                    yield ctx.finding(
                        rule_id=self.id,
                        title=f"{line.description}: billed {line.unit_price} against cap {cap}",
                        severity=Severity.HIGH,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"Invoice {inv.number} charges {line.unit_price} per "
                            f"{line.uom or 'unit'} for {line.description!r}. The contract caps "
                            f"this at {cap}. Overcharge of {over} across {line.qty} units."
                        ),
                        recommended_action=(
                            f"Request a credit note of {amount} {ctx.currency} and ask the "
                            f"vendor to correct the rate card entry before the next billing run."
                        ),
                        invoice=inv,
                        obligation=ob,
                        line_ids=[line.id],
                        amount_at_risk=amount,
                        evidence={
                            "billed_unit_price": str(line.unit_price),
                            "contract_cap": str(cap),
                            "qty": str(line.qty),
                            "overcharge_per_unit": str(over),
                        },
                    )


@register
class EscalatorCapRule(Rule):
    """Price increase steeper than the contract's escalator ceiling.

    Compares each item against its own previous price across the invoice series,
    so it catches drift that no single invoice reveals.
    """

    id = "escalator_cap"
    title = "Price increase exceeds escalator cap"
    consumes = ObligationKind.ESCALATOR_CAP
    dimension = "unit_price_excess"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                (max_pct_raw,) = ob.require("max_pct")
            except ValueError:
                continue
            max_pct = dec(max_pct_raw)
            index = ob.params.get("index")

            # price history per item, in invoice date order
            last_price: dict[str, Decimal] = {}
            for inv in ctx.invoices:
                for line in ctx.priced_lines(inv):
                    if not matches_line(ob.params, line):
                        continue
                    key = item_key(line)
                    prev = last_price.get(key)
                    if prev is None:
                        last_price[key] = line.unit_price
                        continue
                    if line.unit_price <= prev or prev <= 0:
                        last_price[key] = line.unit_price
                        continue

                    rise_pct = (line.unit_price - prev) / prev * Decimal("100")
                    if rise_pct <= max_pct:
                        last_price[key] = line.unit_price
                        continue

                    allowed = prev * (Decimal("1") + max_pct / Decimal("100"))
                    amount = money((line.unit_price - allowed) * line.qty)
                    last_price[key] = line.unit_price
                    if amount <= 0:
                        continue

                    basis = f" indexed to {index}" if index else ""
                    yield ctx.finding(
                        rule_id=self.id,
                        title=(
                            f"{line.description}: price rose "
                            f"{rise_pct.quantize(Decimal('0.01'))}% against a "
                            f"{max_pct}% cap"
                        ),
                        severity=Severity.HIGH,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"{line.description!r} moved from {prev} to {line.unit_price} "
                            f"({rise_pct.quantize(Decimal('0.01'))}%). The contract caps "
                            f"increases at {max_pct}%{basis}, so the highest permitted price "
                            f"is {money(allowed)}."
                        ),
                        recommended_action=(
                            f"Re-rate invoice {inv.number} at {money(allowed)} per unit and "
                            f"claim {amount} {ctx.currency}."
                        ),
                        invoice=inv,
                        obligation=ob,
                        line_ids=[line.id],
                        amount_at_risk=amount,
                        evidence={
                            "previous_price": str(prev),
                            "new_price": str(line.unit_price),
                            "increase_pct": str(rise_pct.quantize(Decimal("0.01"))),
                            "cap_pct": str(max_pct),
                            "max_allowed_price": str(money(allowed)),
                        },
                    )


@register
class PriceFreezeRule(Rule):
    """Any increase at all during a contractual price-hold period."""

    id = "price_freeze"
    title = "Price increased during a price-hold period"
    consumes = ObligationKind.PRICE_FREEZE
    dimension = "unit_price_excess"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            until = ob.valid_to or ob.params.get("until")
            if until is None:
                continue
            until_date = until if hasattr(until, "year") else None
            if until_date is None:
                continue

            baseline: dict[str, Decimal] = {}
            for inv in ctx.invoices:
                if inv.issue_date > until_date:
                    continue
                for line in ctx.priced_lines(inv):
                    if not matches_line(ob.params, line):
                        continue
                    key = item_key(line)
                    if key not in baseline:
                        baseline[key] = line.unit_price
                        continue
                    held = baseline[key]
                    if line.unit_price <= held:
                        continue
                    amount = money((line.unit_price - held) * line.qty)
                    if amount <= 0:
                        continue
                    yield ctx.finding(
                        rule_id=self.id,
                        title=f"{line.description}: increase inside price-hold window",
                        severity=Severity.HIGH,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"Prices are held at {held} until {until_date.isoformat()}, but "
                            f"invoice {inv.number} dated {inv.issue_date.isoformat()} bills "
                            f"{line.unit_price}."
                        ),
                        recommended_action=(
                            f"Reject the increase and claim {amount} {ctx.currency}."
                        ),
                        invoice=inv,
                        obligation=ob,
                        line_ids=[line.id],
                        amount_at_risk=amount,
                        evidence={
                            "held_price": str(held),
                            "billed_price": str(line.unit_price),
                            "hold_until": until_date.isoformat(),
                        },
                    )


@register
class OffRateCardRule(Rule):
    """Charges for items that appear nowhere in the rate card.

    Reported at reduced confidence: an unlisted item is frequently legitimate
    ad-hoc work. It is flagged so a human decides, not so a robot disputes it.
    """

    id = "off_rate_card"
    title = "Item billed but absent from the rate card"
    consumes = ObligationKind.RATE_CAP
    dimension = "off_contract"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        caps = ctx.obligations(self.consumes)
        # A blanket cap (no item selector) covers everything, so nothing is off-card.
        if any(
            not any(k in ob.params for k in ("sku", "description_match", "description_regex"))
            for ob in caps
        ):
            return

        for inv in ctx.invoices:
            for line in ctx.priced_lines(inv):
                if any(matches_line(ob.params, line) for ob in caps):
                    continue
                if line.amount <= 0:
                    continue
                yield ctx.finding(
                    rule_id=self.id,
                    title=f"{line.description}: not on the agreed rate card",
                    severity=Severity.MEDIUM,
                    direction=Direction.RECOVERABLE,
                    explanation=(
                        f"Invoice {inv.number} bills {line.amount} for {line.description!r}, "
                        f"which matches no rate-card entry in this contract. Either the work "
                        f"was authorised outside the agreement or the line is mis-coded."
                    ),
                    recommended_action=(
                        "Ask the vendor which clause authorises this charge, and have the item "
                        "added to the rate card at an agreed price if the work is ongoing."
                    ),
                    invoice=inv,
                    line_ids=[line.id],
                    amount_at_risk=money(line.amount),
                    confidence="0.5",
                    contract_id=ctx.contract.id,
                    evidence={
                        "line_amount": str(line.amount),
                        "rate_card_entries": len(caps),
                    },
                )
