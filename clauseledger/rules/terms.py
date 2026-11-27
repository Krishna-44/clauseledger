"""Rules about dates and payment behaviour.

The notice-period check is the one finding here that is not about an invoice at
all. It is also the one with a hard deadline: every other finding can be chased
next quarter, whereas a notice window closes once and does not reopen.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal
from typing import Iterator

from ..models import Direction, Finding, LineKind, ObligationKind, Severity, money
from .base import Rule, RuleContext, dec, pct_of, register


@register
class PaymentDiscountRule(Rule):
    """Early-payment discounts earned but not deducted, or still available."""

    id = "payment_discount"
    title = "Early-payment discount not captured"
    consumes = ObligationKind.PAYMENT_DISCOUNT
    dimension = "payment_terms"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        for ob in ctx.obligations(self.consumes):
            try:
                pct_raw, days_raw = ob.require("pct", "within_days")
            except ValueError:
                continue
            discount_pct = dec(pct_raw)
            within = int(dec(days_raw, "0"))
            if discount_pct <= 0 or within <= 0:
                continue

            for inv in ctx.invoices:
                # The discount is a percentage of the invoice value, so the base
                # must exclude credits and any discount already deducted —
                # otherwise taking part of the discount shrinks the base and
                # quietly reduces what is still owed.
                base = inv.subtotal(
                    exclude=(LineKind.TAX, LineKind.DISCOUNT, LineKind.CREDIT)
                )
                if base <= 0:
                    continue
                available = pct_of(base, discount_pct)
                taken = money(sum(
                    (abs(ln.amount) for ln in inv.of_kind(LineKind.DISCOUNT)),
                    Decimal("0"),
                ))
                if taken >= available:
                    continue
                missed = money(available - taken)
                deadline = inv.issue_date + _dt.timedelta(days=within)

                if inv.paid_date is not None:
                    if inv.paid_date > deadline:
                        continue  # paid late; the discount was never earned
                    yield ctx.finding(
                        rule_id=self.id,
                        title=(
                            f"Invoice {inv.number}: {discount_pct}% early-payment discount "
                            f"earned but not taken"
                        ),
                        severity=Severity.MEDIUM,
                        direction=Direction.RECOVERABLE,
                        explanation=(
                            f"Invoice {inv.number} was paid on "
                            f"{inv.paid_date.isoformat()}, inside the {within}-day window "
                            f"ending {deadline.isoformat()}. That earned "
                            f"{discount_pct}% of {base} ({available}), of which "
                            f"{taken} was deducted."
                        ),
                        recommended_action=(
                            f"Claim {missed} {ctx.currency} as a credit, and set the discount "
                            f"to apply automatically in the payment run."
                        ),
                        invoice=inv,
                        obligation=ob,
                        amount_at_risk=missed,
                        evidence={
                            "paid_date": inv.paid_date.isoformat(),
                            "discount_deadline": deadline.isoformat(),
                            "discount_pct": str(discount_pct),
                            "discount_available": str(available),
                            "discount_taken": str(taken),
                        },
                    )
                elif ctx.today <= deadline:
                    days_left = (deadline - ctx.today).days
                    yield ctx.finding(
                        rule_id=self.id,
                        title=(
                            f"Invoice {inv.number}: {missed} discount still available "
                            f"for {days_left} days"
                        ),
                        severity=Severity.LOW,
                        direction=Direction.INFORMATIONAL,
                        explanation=(
                            f"Paying invoice {inv.number} by {deadline.isoformat()} "
                            f"captures {discount_pct}% of {base} = {available} "
                            f"{ctx.currency}."
                        ),
                        recommended_action=f"Schedule payment on or before {deadline.isoformat()}.",
                        invoice=inv,
                        obligation=ob,
                        amount_at_risk=Decimal("0"),
                        evidence={
                            "discount_deadline": deadline.isoformat(),
                            "discount_value": str(available),
                            "days_remaining": days_left,
                        },
                    )


@register
class NoticePeriodRule(Rule):
    """A renewal notice window that is open, closing, or already missed.

    Reported against annualised spend, because the money at stake is not the
    invoice in front of you — it is another full term of the contract.
    """

    id = "notice_period"
    title = "Renewal notice window"
    consumes = ObligationKind.NOTICE_PERIOD
    dimension = "renewal"

    WARN_DAYS = 30

    @staticmethod
    def _renewal_notices(ctx: RuleContext) -> list:
        """Only notices that govern the term, not rate-change notices."""
        return [
            o for o in ctx.obligations(ObligationKind.NOTICE_PERIOD)
            if o.params.get("purpose", "renewal") in ("renewal", "unspecified")
        ]

    def applicable(self, ctx: RuleContext) -> bool:
        # Unlike every other rule this one needs no invoices to be useful.
        return bool(self._renewal_notices(ctx))

    def skip_reason(self, ctx: RuleContext) -> str:
        if ctx.obligations(ObligationKind.NOTICE_PERIOD):
            return (
                f"{self.id}: the contract's notice periods all govern rate changes, "
                f"not renewal"
            )
        return f"{self.id}: contract states no notice period"

    def run(self, ctx: RuleContext) -> Iterator[Finding]:
        contract = ctx.contract
        term_end = contract.effective_to
        if term_end is None:
            return

        for ob in self._renewal_notices(ctx):
            try:
                (days_raw,) = ob.require("days")
            except ValueError:
                continue
            days = int(dec(days_raw, "0"))
            if days <= 0:
                continue

            window_opens = term_end - _dt.timedelta(days=days)
            committed = self._annualised_spend(ctx)
            today = ctx.today

            if today > window_opens and today <= term_end:
                left = (term_end - today).days
                missed = today > window_opens
                yield ctx.finding(
                    rule_id=self.id,
                    title=(
                        f"Notice window for {contract.counterparty} closed "
                        f"{(today - window_opens).days} days ago"
                        if missed else
                        f"Notice window closes in {(window_opens - today).days} days"
                    ),
                    severity=Severity.HIGH,
                    direction=Direction.EXPOSURE if contract.auto_renews else Direction.INFORMATIONAL,
                    explanation=(
                        f"The contract requires {days} days' written notice before the term "
                        f"ends on {term_end.isoformat()}, so notice had to be served by "
                        f"{window_opens.isoformat()}. Today is {today.isoformat()}"
                        + (
                            f" — the window has closed and the agreement auto-renews, "
                            f"committing roughly {committed:,.2f} {ctx.currency} to another "
                            f"term at the current run-rate. That is a commitment, not a "
                            f"loss, so nothing is claimed for it here; the cost is that any "
                            f"leakage found in this report now repeats for a further term "
                            f"unless the rate card is corrected."
                            if contract.auto_renews else
                            f", with {left} days left in the term."
                        )
                    ),
                    recommended_action=(
                        "Check whether the vendor will accept late notice as a commercial "
                        "courtesy; if not, use the renewal to renegotiate rather than "
                        "simply absorbing another term."
                        if contract.auto_renews else
                        "Decide on renewal now and serve notice in writing if exiting."
                    ),
                    obligation=ob,
                    # Deliberately zero. Quoting a year of spend as "at risk" would
                    # dwarf every real finding in this report with a number that is
                    # not a claim against anyone.
                    amount_at_risk=Decimal("0"),
                    confidence="0.9",
                    evidence={
                        "term_end": term_end.isoformat(),
                        "notice_days": days,
                        "notice_deadline": window_opens.isoformat(),
                        "auto_renews": contract.auto_renews,
                        "committed_value_next_term": str(committed),
                    },
                )
            elif _dt.timedelta(0) <= (window_opens - today) <= _dt.timedelta(days=self.WARN_DAYS):
                yield ctx.finding(
                    rule_id=self.id,
                    title=(
                        f"Notice deadline for {contract.counterparty} in "
                        f"{(window_opens - today).days} days"
                    ),
                    severity=Severity.MEDIUM,
                    direction=Direction.INFORMATIONAL,
                    explanation=(
                        f"Written notice must be served by {window_opens.isoformat()} "
                        f"({days} days before the term ends {term_end.isoformat()})."
                    ),
                    recommended_action=(
                        "Put the renew-or-exit decision on this week's agenda; the findings "
                        "in this report are the leverage for that conversation."
                    ),
                    obligation=ob,
                    amount_at_risk=Decimal("0"),
                    evidence={
                        "notice_deadline": window_opens.isoformat(),
                        "term_end": term_end.isoformat(),
                        "committed_value_next_term": str(committed),
                    },
                )

    @staticmethod
    def _annualised_spend(ctx: RuleContext) -> Decimal:
        """Extrapolate a yearly figure from the invoices actually seen.

        Measured over the service periods the invoices cover, not the gap
        between their issue dates. Four monthly invoices issued mid-month span
        88 days by issue date but bill 120 days of service, and dividing by the
        shorter span inflates the annual figure by nearly half.
        """
        if not ctx.invoices:
            return Decimal("0")
        total = sum((i.subtotal() for i in ctx.invoices), Decimal("0"))

        starts = [i.covers()[0] for i in ctx.invoices]
        ends = [i.covers()[1] for i in ctx.invoices]
        span_days = (max(ends) - min(starts)).days + 1

        if len(ctx.invoices) == 1 or span_days < 28:
            return money(total)
        return money(total / Decimal(span_days) * Decimal("365"))
