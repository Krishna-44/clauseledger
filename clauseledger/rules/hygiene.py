"""Document-integrity checks that need no contract term.

Arithmetic, duplicates, unit basis and tax. Unglamorous, and historically the
largest single bucket of recovered cash in accounts-payable audits.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Iterator

from ..models import Direction, Finding, LineKind, ObligationKind, Severity, money
from .base import Rule, RuleContext, dec, matches_line, pct_of, register


@register
class LineMathRule(Rule):
    """qty x unit_price must equal the line amount, and the lines must equal the total."""

    id = "line_math"
    title = "Invoice arithmetic does not add up"
    consumes = None
    dimension = "arithmetic"

    TOLERANCE = Decimal("0.02")

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for inv in ctx.invoices:
            for line in inv.lines:
                if line.unit_price == 0 or line.kind is LineKind.TAX:
                    continue
                expected = line.expected_amount()
                diff = money(line.amount - expected)
                if abs(diff) <= self.TOLERANCE:
                    continue
                overbilled = diff > 0
                yield ctx.finding(
                    rule_id=self.id,
                    title=f"{line.description}: line total off by {diff}",
                    severity=Severity.HIGH,
                    direction=Direction.RECOVERABLE if overbilled else Direction.INFORMATIONAL,
                    explanation=(
                        f"Invoice {inv.number} line {line.id}: {line.qty} x "
                        f"{line.unit_price} is {expected}, but the line reads {line.amount}."
                    ),
                    recommended_action=(
                        f"Request a corrected invoice; claim {abs(diff)} {ctx.currency}."
                        if overbilled else
                        "Flagged for completeness — this one is in our favour."
                    ),
                    invoice=inv,
                    line_ids=[line.id],
                    amount_at_risk=money(abs(diff)) if overbilled else Decimal("0"),
                    contract_id=ctx.contract.id,
                    evidence={
                        "qty": str(line.qty),
                        "unit_price": str(line.unit_price),
                        "expected_amount": str(expected),
                        "stated_amount": str(line.amount),
                    },
                )

            if inv.stated_total is not None:
                computed = inv.computed_total()
                diff = money(inv.stated_total - computed)
                if abs(diff) > self.TOLERANCE:
                    yield ctx.finding(
                        rule_id=self.id,
                        title=f"Invoice {inv.number}: total off by {diff}",
                        severity=Severity.HIGH,
                        direction=(
                            Direction.RECOVERABLE if diff > 0 else Direction.INFORMATIONAL
                        ),
                        explanation=(
                            f"Lines sum to {computed} but the invoice total reads "
                            f"{inv.stated_total}."
                        ),
                        recommended_action="Withhold payment until the vendor reissues.",
                        invoice=inv,
                        amount_at_risk=money(abs(diff)) if diff > 0 else Decimal("0"),
                        contract_id=ctx.contract.id,
                        evidence={
                            "stated_total": str(inv.stated_total),
                            "computed_total": str(computed),
                        },
                    )


@register
class DuplicateInvoiceRule(Rule):
    """The same charge arriving twice.

    Exact number re-use is reported with certainty. A different number carrying
    an identical date, total and line shape is reported as probable, because
    legitimate repeats do happen on recurring services.
    """

    id = "duplicate_invoice"
    title = "Duplicate invoice"
    consumes = None
    dimension = "duplicate"
    claims_whole_invoice = True

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        by_number: dict[tuple[str, str], list] = defaultdict(list)
        # key is normalised for matching; the message quotes the original.
        by_shape: dict[tuple, list] = defaultdict(list)

        for inv in ctx.invoices:
            by_number[(inv.vendor.strip().lower(), inv.number.strip().lower())].append(inv)
            shape = (
                inv.vendor.strip().lower(),
                inv.issue_date,
                str(inv.computed_total()),
                tuple(sorted((ln.description.strip().lower(), str(ln.amount))
                             for ln in inv.lines)),
            )
            by_shape[shape].append(inv)

        seen_pairs: set[tuple[str, str]] = set()

        for (_vendor, number), group in by_number.items():
            if len(group) < 2:
                continue
            for dup in group[1:]:
                seen_pairs.add(tuple(sorted((group[0].id, dup.id))))
                shown = dup.number
                yield ctx.finding(
                    rule_id=self.id,
                    title=f"Invoice number {shown} submitted {len(group)} times",
                    severity=Severity.HIGH,
                    direction=Direction.RECOVERABLE,
                    explanation=(
                        f"Invoice number {shown!r} appears {len(group)} times for this "
                        f"vendor. The repeat dated {dup.issue_date.isoformat()} totals "
                        f"{dup.computed_total()}."
                    ),
                    recommended_action=(
                        f"Block payment and recover {dup.computed_total()} {ctx.currency} "
                        f"if already paid."
                    ),
                    invoice=dup,
                    amount_at_risk=dup.computed_total(),
                    contract_id=ctx.contract.id,
                    evidence={
                        "invoice_number": shown,
                        "occurrences": [i.issue_date.isoformat() for i in group],
                    },
                )

        for shape, group in by_shape.items():
            if len(group) < 2:
                continue
            for dup in group[1:]:
                pair = tuple(sorted((group[0].id, dup.id)))
                if pair in seen_pairs:
                    continue
                yield ctx.finding(
                    rule_id=self.id,
                    title=f"Invoice {dup.number} looks like a re-issue of {group[0].number}",
                    severity=Severity.MEDIUM,
                    direction=Direction.RECOVERABLE,
                    explanation=(
                        f"Invoices {group[0].number} and {dup.number} share the same date "
                        f"({dup.issue_date.isoformat()}), the same total "
                        f"({dup.computed_total()}) and identical line descriptions under "
                        f"different numbers."
                    ),
                    recommended_action=(
                        "Confirm with the vendor before paying the second — recurring charges "
                        "can legitimately repeat."
                    ),
                    invoice=dup,
                    amount_at_risk=dup.computed_total(),
                    confidence="0.6",
                    contract_id=ctx.contract.id,
                    evidence={"matches_invoice": group[0].number},
                )


@register
class UomBasisRule(Rule):
    """Billed in a different unit from the one the contract priced."""

    id = "uom_basis"
    title = "Billing unit differs from the contracted basis"
    consumes = ObligationKind.UOM_BASIS
    dimension = "uom"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                (required,) = ob.require("uom")
            except ValueError:
                continue
            required_norm = str(required).strip().lower()

            for inv in ctx.invoices:
                for line in ctx.priced_lines(inv):
                    if not matches_line(ob.params, line):
                        continue
                    if line.uom is None:
                        continue
                    if line.uom.strip().lower() == required_norm:
                        continue

                    factor = ob.params.get("units_per")
                    if factor is not None:
                        f = dec(factor, "1")
                        if f > 0:
                            correct = money(line.amount / f)
                            over = money(line.amount - correct)
                            if over > 0:
                                yield ctx.finding(
                                    rule_id=self.id,
                                    title=(
                                        f"{line.description}: billed per {line.uom}, "
                                        f"contracted per {required}"
                                    ),
                                    severity=Severity.HIGH,
                                    direction=Direction.RECOVERABLE,
                                    explanation=(
                                        f"The contract prices {line.description!r} per "
                                        f"{required}; invoice {inv.number} bills per "
                                        f"{line.uom}. At {f} {line.uom} per {required} the "
                                        f"line should be {correct}, not {line.amount}."
                                    ),
                                    recommended_action=(
                                        f"Re-rate on the contracted basis and claim {over} "
                                        f"{ctx.currency}."
                                    ),
                                    invoice=inv,
                                    obligation=ob,
                                    line_ids=[line.id],
                                    amount_at_risk=over,
                                    evidence={
                                        "billed_uom": line.uom,
                                        "contract_uom": str(required),
                                        "units_per": str(f),
                                        "corrected_amount": str(correct),
                                    },
                                )
                            continue

                    yield ctx.finding(
                        rule_id=self.id,
                        title=(
                            f"{line.description}: billed per {line.uom}, "
                            f"contracted per {required}"
                        ),
                        severity=Severity.MEDIUM,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"Invoice {inv.number} bills {line.description!r} per "
                            f"{line.uom} while the contract prices it per {required}. "
                            f"No conversion factor is recorded, so the whole line "
                            f"({line.amount}) needs re-rating before payment."
                        ),
                        recommended_action=(
                            "Ask the vendor to restate the line on the contracted basis, then "
                            "re-run this audit."
                        ),
                        invoice=inv,
                        obligation=ob,
                        line_ids=[line.id],
                        amount_at_risk=money(line.amount),
                        confidence="0.5",
                        evidence={
                            "billed_uom": line.uom,
                            "contract_uom": str(required),
                        },
                    )


@register
class TaxRateRule(Rule):
    """Tax applied at the wrong rate, in either direction."""

    id = "tax_rate"
    title = "Tax charged at an unexpected rate"
    consumes = ObligationKind.TAX_RATE
    dimension = "tax"

    #: Real billing engines compute tax per line and round each one, so a few
    #: cents of drift on a six-figure invoice is arithmetic, not overbilling.
    #: The tolerance is the larger of one currency unit and 0.5% of expected.
    FLOOR = Decimal("1.00")
    RELATIVE = Decimal("0.005")

    def _tolerance(self, expected: Decimal) -> Decimal:
        return max(self.FLOOR, (expected * self.RELATIVE).copy_abs())

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                (expected_raw,) = ob.require("expected_pct")
            except ValueError:
                continue
            expected_pct = dec(expected_raw)

            for inv in ctx.invoices:
                tax_lines = inv.of_kind(LineKind.TAX)
                if not tax_lines:
                    continue
                base = inv.subtotal(exclude=(LineKind.TAX,))
                if base <= 0:
                    continue
                charged = money(sum((ln.amount for ln in tax_lines), Decimal("0")))
                expected = pct_of(base, expected_pct)
                diff = money(charged - expected)
                if abs(diff) <= self._tolerance(expected):
                    continue

                over = diff > 0
                actual_pct = (charged / base * Decimal("100")).quantize(Decimal("0.01"))
                yield ctx.finding(
                    rule_id=self.id,
                    title=(
                        f"Invoice {inv.number}: tax at {actual_pct}%, expected "
                        f"{expected_pct}%"
                    ),
                    severity=Severity.MEDIUM,
                    direction=Direction.RECOVERABLE if over else Direction.EXPOSURE,
                    explanation=(
                        f"Tax of {charged} on a base of {base} is {actual_pct}%. The "
                        f"contract or governing rate is {expected_pct}%, which gives "
                        f"{expected}."
                        + ("" if over else " Under-charged tax is usually our liability, "
                                           "not a saving.")
                    ),
                    recommended_action=(
                        f"Claim {abs(diff)} {ctx.currency} back." if over else
                        f"Provision for {abs(diff)} {ctx.currency} and have the vendor "
                        f"reissue — under-collected tax tends to resurface at assessment."
                    ),
                    invoice=inv,
                    obligation=ob,
                    line_ids=[ln.id for ln in tax_lines],
                    amount_at_risk=money(abs(diff)),
                    evidence={
                        "taxable_base": str(base),
                        "tax_charged": str(charged),
                        "tax_expected": str(expected),
                        "effective_pct": str(actual_pct),
                        "expected_pct": str(expected_pct),
                        "tolerance_applied": str(self._tolerance(expected)),
                    },
                )
