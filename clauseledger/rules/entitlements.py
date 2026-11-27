"""Rules for charges that must be earned, and credits that must be given.

These are the findings a payment-history audit cannot reach. Spotting a
surcharge that outlived its trigger, or a volume rebate that was never
invoked, requires reading the contract rather than the ledger.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Iterator

from ..models import (
    Direction,
    Finding,
    Invoice,
    LineKind,
    ObligationKind,
    Severity,
    money,
)
from .base import (
    Rule,
    RuleContext,
    dec,
    in_window,
    matches_line,
    pct_of,
    register,
    surcharge_code,
)


@register
class SurchargeRule(Rule):
    """Surcharges that are unauthorised, expired, or above their cap."""

    id = "surcharge"
    title = "Surcharge not permitted by the contract"
    consumes = ObligationKind.SURCHARGE_ALLOWED
    dimension = "surcharge"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        permits = ctx.obligations(self.consumes)

        for inv in ctx.invoices:
            base = inv.subtotal(exclude=(LineKind.TAX, LineKind.SURCHARGE, LineKind.CREDIT,
                                         LineKind.DISCOUNT))
            for line in inv.of_kind(LineKind.SURCHARGE, LineKind.FREIGHT):
                if line.amount <= 0:
                    continue
                code = surcharge_code(line)
                matching = [p for p in permits if self._permits(p, line, code)]

                if not matching:
                    yield ctx.finding(
                        rule_id=self.id,
                        title=f"Unauthorised surcharge: {line.description}",
                        severity=Severity.HIGH,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"Invoice {inv.number} carries {line.amount} for "
                            f"{line.description!r}. No clause in this contract authorises a "
                            f"surcharge of this kind."
                        ),
                        recommended_action=(
                            f"Dispute the full {money(line.amount)} {ctx.currency} and require "
                            f"written authority for any accessorial before it is billed again."
                        ),
                        invoice=inv,
                        line_ids=[line.id],
                        amount_at_risk=money(line.amount),
                        contract_id=ctx.contract.id,
                        confidence="0.8",
                        evidence={"surcharge_code": code, "amount": str(line.amount)},
                    )
                    continue

                permit = matching[0]

                # Expired trigger — the clause existed, its window has closed.
                if not permit.active_on(inv.issue_date):
                    window = (
                        f"{permit.valid_from.isoformat() if permit.valid_from else 'start'}"
                        f" to {permit.valid_to.isoformat() if permit.valid_to else 'open'}"
                    )
                    yield ctx.finding(
                        rule_id=self.id,
                        title=f"Expired surcharge still billed: {line.description}",
                        severity=Severity.HIGH,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"The clause permitting {line.description!r} applied only {window}. "
                            f"Invoice {inv.number} is dated {inv.issue_date.isoformat()}, after "
                            f"that window closed, yet still carries {line.amount}."
                        ),
                        recommended_action=(
                            f"Claim {money(line.amount)} {ctx.currency} and ask the vendor to "
                            f"remove the surcharge from the billing template — it will otherwise "
                            f"recur every cycle."
                        ),
                        invoice=inv,
                        obligation=permit,
                        line_ids=[line.id],
                        amount_at_risk=money(line.amount),
                        evidence={
                            "surcharge_code": code,
                            "permitted_window": window,
                            "invoice_date": inv.issue_date.isoformat(),
                        },
                    )
                    continue

                # Within window but over its ceiling.
                over, detail = self._excess(permit, line, base)
                if over > 0:
                    yield ctx.finding(
                        rule_id=self.id,
                        title=f"Surcharge above its cap: {line.description}",
                        severity=Severity.MEDIUM,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"{line.description!r} is capped at {detail}, which permits "
                            f"{money(line.amount - over)} on invoice {inv.number}. "
                            f"{line.amount} was billed."
                        ),
                        recommended_action=f"Claim the excess of {over} {ctx.currency}.",
                        invoice=inv,
                        obligation=permit,
                        line_ids=[line.id],
                        amount_at_risk=over,
                        evidence={
                            "billed": str(line.amount),
                            "cap": detail,
                            "base": str(base),
                        },
                    )

    @staticmethod
    def _permits(permit, line, code: str) -> bool:
        want = permit.params.get("code")
        if want and str(want).strip().upper() == code:
            return True
        return matches_line(permit.params, line) and bool(
            permit.params.get("description_match") or permit.params.get("description_regex")
        )

    @staticmethod
    def _excess(permit, line, base: Decimal) -> tuple[Decimal, str]:
        if permit.params.get("max_amount") is not None:
            cap = dec(permit.params["max_amount"])
            return max(money(line.amount - cap), Decimal("0")), f"{cap} flat"
        if permit.params.get("max_pct_of_base") is not None:
            p = dec(permit.params["max_pct_of_base"])
            cap = pct_of(base, p)
            return max(money(line.amount - cap), Decimal("0")), f"{p}% of {base}"
        return Decimal("0"), "no ceiling stated"


@register
class VolumeRebateRule(Rule):
    """A rebate the volume earned but the vendor never credited."""

    id = "volume_rebate"
    title = "Earned volume rebate not credited"
    consumes = ObligationKind.VOLUME_REBATE
    dimension = "rebate"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                (rebate_pct_raw,) = ob.require("rebate_pct")
            except ValueError:
                continue
            rebate_pct = dec(rebate_pct_raw)
            thr_qty = dec(ob.params.get("threshold_qty"), "0")
            thr_amt = dec(ob.params.get("threshold_amount"), "0")

            qualifying = [
                i for i in ctx.invoices
                if in_window(i.issue_date, ob.valid_from, ob.valid_to)
            ]
            if not qualifying:
                continue

            total_qty = Decimal("0")
            total_amt = Decimal("0")
            lines_by_invoice: dict[str, list[str]] = {}
            for inv in qualifying:
                for line in ctx.priced_lines(inv):
                    if not matches_line(ob.params, line):
                        continue
                    total_qty += line.qty
                    total_amt += line.amount
                    lines_by_invoice.setdefault(inv.id, []).append(line.id)

            if not lines_by_invoice:
                continue

            met_qty = thr_qty > 0 and total_qty >= thr_qty
            met_amt = thr_amt > 0 and total_amt >= thr_amt
            if not (met_qty or met_amt):
                continue

            earned = pct_of(money(total_amt), rebate_pct)
            credited = self._credits_given(qualifying, ob)
            shortfall = money(earned - credited)
            if shortfall <= 0:
                continue

            threshold_desc = (
                f"{thr_qty} units" if met_qty else f"{thr_amt} {ctx.currency} of spend"
            )
            yield ctx.finding(
                rule_id=self.id,
                title=f"Volume rebate of {rebate_pct}% earned but not credited",
                severity=Severity.HIGH,
                direction=Direction.RECOVERABLE,
                explanation=(
                    f"Across {len(qualifying)} invoices the qualifying volume reached "
                    f"{total_qty} units / {money(total_amt)} {ctx.currency}, passing the "
                    f"{threshold_desc} threshold. That earns {rebate_pct}% "
                    f"({earned} {ctx.currency}); only {credited} has been credited."
                ),
                recommended_action=(
                    f"Invoke the rebate clause in writing and claim {shortfall} "
                    f"{ctx.currency}. Rebates usually have their own claim deadline — check "
                    f"it before the period closes."
                ),
                obligation=ob,
                line_ids=sorted({lid for ids in lines_by_invoice.values() for lid in ids}),
                amount_at_risk=shortfall,
                evidence={
                    "qualifying_qty": str(total_qty),
                    "qualifying_spend": str(money(total_amt)),
                    "threshold": threshold_desc,
                    "rebate_pct": str(rebate_pct),
                    "rebate_earned": str(earned),
                    "rebate_credited": str(credited),
                    "invoices": [i.number for i in qualifying],
                },
            )

    @staticmethod
    def _credits_given(invoices: list[Invoice], ob) -> Decimal:
        """Sum credit/discount lines that look like this rebate being honoured."""
        tag = str(ob.params.get("credit_match", "rebate")).lower()
        total = Decimal("0")
        for inv in invoices:
            for line in inv.of_kind(LineKind.CREDIT, LineKind.DISCOUNT):
                if line.meta.get("rebate") is True or tag in line.description.lower():
                    total += abs(line.amount)
        return money(total)


#: Metric keys are machine-friendly; findings are read by people.
_METRIC_LABELS = {
    "uptime_pct": "Uptime",
    "on_time_pct": "On-time delivery",
    "fill_rate_pct": "Fill rate",
}


def _metric_label(metric: str) -> str:
    return _METRIC_LABELS.get(metric, metric.replace("_pct", "").replace("_", " ").title())


@register
class SlaCreditRule(Rule):
    """Service-level credits owed because the vendor missed its own target."""

    id = "sla_credit"
    title = "SLA credit owed but not applied"
    consumes = ObligationKind.SLA_CREDIT
    dimension = "sla_credit"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                metric, threshold_raw, credit_raw = ob.require(
                    "metric", "threshold", "credit_pct"
                )
            except ValueError:
                continue
            threshold = dec(threshold_raw)
            credit_pct = dec(credit_raw)

            for inv in ctx.invoices:
                if metric not in inv.metrics:
                    continue
                observed = dec(inv.metrics[metric])
                if observed >= threshold:
                    continue

                service_base = money(sum(
                    (ln.amount for ln in ctx.priced_lines(inv)), Decimal("0")
                ))
                owed = pct_of(service_base, credit_pct)
                applied = money(sum(
                    (abs(ln.amount) for ln in inv.of_kind(LineKind.CREDIT)
                     if "sla" in ln.description.lower()
                     or "service level" in ln.description.lower()
                     or ln.meta.get("sla") is True),
                    Decimal("0"),
                ))
                shortfall = money(owed - applied)
                if shortfall <= 0:
                    continue

                label = _metric_label(metric)
                yield ctx.finding(
                    rule_id=self.id,
                    title=f"{label} of {observed}% breached the {threshold}% target",
                    severity=Severity.MEDIUM,
                    direction=Direction.RECOVERABLE,
                    explanation=(
                        f"Invoice {inv.number} reports {label.lower()} of {observed}% "
                        f"against a contractual {threshold}%. The breach entitles us to a "
                        f"{credit_pct}% credit on {service_base} {ctx.currency} "
                        f"({owed}); {applied} was applied."
                    ),
                    recommended_action=(
                        f"Claim the {shortfall} {ctx.currency} service credit. Many SLA "
                        f"clauses require the customer to request the credit within a fixed "
                        f"window, so file it now rather than at renewal."
                    ),
                    invoice=inv,
                    obligation=ob,
                    line_ids=[ln.id for ln in ctx.priced_lines(inv)],
                    amount_at_risk=shortfall,
                    evidence={
                        "metric": metric,
                        "observed": str(observed),
                        "threshold": str(threshold),
                        "credit_pct": str(credit_pct),
                        "credit_owed": str(owed),
                        "credit_applied": str(applied),
                    },
                )


@register
class MinCommitmentRule(Rule):
    """Spend tracking below a committed minimum — exposure, not recovery.

    Judged on pace, not on raw total. Comparing a full-year commitment against
    four months of invoices always shows a shortfall, which is an alarm that
    fires every time and so gets ignored. What matters is whether the run-rate
    projects short by the end of the period.
    """

    id = "min_commitment"
    title = "Minimum spend commitment at risk"
    consumes = ObligationKind.MIN_COMMITMENT
    dimension = "commitment"

    #: Tolerance on the projection — a 2% miss is noise, not a finding.
    SLACK = Decimal("0.98")

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                (amount_raw,) = ob.require("amount")
            except ValueError:
                continue
            commitment = dec(amount_raw)
            if commitment <= 0:
                continue

            start = ob.valid_from or ctx.contract.effective_from
            end = ob.valid_to or ctx.contract.effective_to
            window = [
                i for i in ctx.invoices if in_window(i.issue_date, ob.valid_from, ob.valid_to)
            ]
            spend = money(sum((i.subtotal() for i in window), Decimal("0")))
            period = ob.params.get("period", "the commitment period")

            elapsed = self._elapsed_fraction(start, end, ctx.today)
            if elapsed is None:
                # No period to pace against; fall back to a plain comparison.
                if spend >= commitment:
                    continue
                shortfall = money(commitment - spend)
                projected = spend
                explanation = (
                    f"The contract commits us to {commitment:,.2f} {ctx.currency} over "
                    f"{period}. Invoiced spend is {spend:,.2f}, leaving a "
                    f"{shortfall:,.2f} shortfall. The contract states no dates, so this "
                    f"is a raw comparison rather than a run-rate."
                )
            else:
                projected = money(spend / elapsed) if elapsed > 0 else Decimal("0")
                if projected >= commitment * self.SLACK:
                    continue
                shortfall = money(commitment - projected)
                explanation = (
                    f"The contract commits us to {commitment:,.2f} {ctx.currency} over "
                    f"{period}. {int(elapsed * 100)}% of the period has elapsed and "
                    f"{spend:,.2f} has been invoiced, which projects to "
                    f"{projected:,.2f} by the end of the term — "
                    f"{shortfall:,.2f} short."
                )

            if shortfall <= 0:
                continue

            yield ctx.finding(
                rule_id=self.id,
                title=(
                    f"On pace to miss the minimum commitment by "
                    f"{shortfall:,.2f} {ctx.currency}"
                ),
                severity=Severity.MEDIUM,
                direction=Direction.EXPOSURE,
                explanation=explanation,
                recommended_action=(
                    "Either redirect spend to this vendor before the period closes or open "
                    "a renegotiation — a shortfall is far cheaper to fix before it is "
                    "invoiced as a true-up."
                ),
                obligation=ob,
                amount_at_risk=shortfall,
                evidence={
                    "commitment": str(commitment),
                    "spend_to_date": str(spend),
                    "period_elapsed_pct": (
                        str(int(elapsed * 100)) if elapsed is not None else "unknown"
                    ),
                    "projected_spend": str(projected),
                    "shortfall": str(shortfall),
                    "invoices_counted": len(window),
                },
            )

    @staticmethod
    def _elapsed_fraction(start, end, today) -> Decimal | None:
        """How much of the commitment period has passed, as a 0..1 fraction."""
        if start is None or end is None or end <= start:
            return None
        total = Decimal((end - start).days + 1)
        gone = Decimal((min(today, end) - start).days + 1)
        if gone <= 0:
            return None
        return max(min(gone / total, Decimal("1")), Decimal("0"))
