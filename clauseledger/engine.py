"""Audit orchestration.

The engine runs every applicable rule, then does one thing that distinguishes a
credible audit from a long list: it refuses to double-count.

If a rate cap says a line is 150 over and an escalator cap says the same line is
90 over, those are two arguments for one overcharge, not 240 of leakage. The
engine keeps the strongest claim on each (dimension, line) pair and demotes the
rest to informational, carrying a note that says which finding superseded them.
A total you can take to a vendor is worth more than a total that looks big.
"""

from __future__ import annotations

import datetime as _dt
from collections import defaultdict
from decimal import Decimal
from typing import Iterable, Sequence

from .models import (
    AuditReport,
    Contract,
    Direction,
    Finding,
    Invoice,
    Severity,
    money,
)
from .rules import Rule, RuleContext, all_rules


class RuleFailure(Exception):
    """A rule raised. Recorded in the report rather than aborting the audit."""


def audit(
    contract: Contract,
    invoices: Iterable[Invoice],
    *,
    today: _dt.date | None = None,
    rules: Sequence[Rule] | None = None,
    suppress_overlaps: bool = True,
    strict: bool = False,
) -> AuditReport:
    """Audit ``invoices`` against ``contract`` and return a report.

    Parameters
    ----------
    today:
        Fixes "now" so reports are reproducible in tests and in CI.
    rules:
        Override the default rule set.
    suppress_overlaps:
        Demote competing claims on the same lines. Turn off only to inspect raw
        rule output.
    strict:
        Re-raise rule errors instead of recording them as skips.
    """
    invoices = list(invoices)
    ruleset = list(rules) if rules is not None else all_rules()
    ctx = RuleContext(contract, invoices, today=today)

    findings: list[Finding] = []
    ran: list[str] = []
    skipped: list[str] = []

    for rule in ruleset:
        if not rule.applicable(ctx):
            skipped.append(rule.skip_reason(ctx))
            continue
        try:
            produced = list(rule.run(ctx))
        except Exception as exc:  # a broken rule must not void the whole audit
            if strict:
                raise RuleFailure(f"{rule.id} failed: {exc}") from exc
            skipped.append(f"{rule.id}: errored ({exc.__class__.__name__}: {exc})")
            continue
        ran.append(rule.id)
        findings.extend(produced)

    dimensions = {r.id: r.dimension for r in ruleset}
    whole_invoice = {r.id for r in ruleset if r.claims_whole_invoice}
    if suppress_overlaps:
        findings = _suppress_overlaps(findings, dimensions)
        findings = _subsume_whole_invoice(findings, whole_invoice)

    report = AuditReport(
        contract_id=contract.id,
        counterparty=contract.counterparty,
        currency=contract.currency,
        invoices_examined=len(invoices),
        obligations_checked=len(contract.obligations),
        rules_run=ran,
        findings=sorted(findings, key=lambda f: f.sort_key()),
        skipped=skipped,
    )
    return report


def _suppress_overlaps(
    findings: list[Finding],
    dimensions: dict[str, str],
) -> list[Finding]:
    """Keep the largest recoverable claim per (dimension, invoice, line set)."""
    groups: dict[tuple, list[Finding]] = defaultdict(list)
    passthrough: list[Finding] = []

    for f in findings:
        dim = dimensions.get(f.rule_id, f.rule_id)
        if f.direction is not Direction.RECOVERABLE or not f.line_ids:
            passthrough.append(f)
            continue
        groups[(dim, f.invoice_id or "", tuple(sorted(f.line_ids)))].append(f)

    kept: list[Finding] = []
    for group in groups.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        group.sort(key=lambda f: (-f.amount_at_risk, f.rule_id))
        winner, *losers = group
        kept.append(winner)
        for loser in losers:
            kept.append(
                loser.model_copy(
                    update={
                        "direction": Direction.INFORMATIONAL,
                        "severity": Severity.INFO,
                        "amount_at_risk": loser.amount_at_risk * 0,
                        "explanation": (
                            f"{loser.explanation} "
                            f"[Not added to the total: the same charge is already claimed "
                            f"under '{winner.rule_id}' at {winner.amount_at_risk}, which is "
                            f"the stronger argument. Kept here as a fallback position.]"
                        ),
                        "evidence": {
                            **loser.evidence,
                            "superseded_by": winner.rule_id,
                            "original_amount_at_risk": str(loser.amount_at_risk),
                        },
                    }
                )
            )

    return passthrough + kept


def _subsume_whole_invoice(
    findings: list[Finding],
    whole_invoice_rules: set[str],
) -> list[Finding]:
    """Fold line-level claims into a claim against the entire invoice.

    A duplicate invoice is disputed in full. Any rate overcharge or off-contract
    item on that same document is money already inside the duplicate claim, and
    counting both inflates the total with charges that exist only once.
    """
    claimed: set[str] = {
        f.invoice_id
        for f in findings
        if f.rule_id in whole_invoice_rules
        and f.direction is Direction.RECOVERABLE
        and f.invoice_id
    }
    if not claimed:
        return findings

    out: list[Finding] = []
    for f in findings:
        subsumed = (
            f.invoice_id in claimed
            and f.rule_id not in whole_invoice_rules
            and f.direction is Direction.RECOVERABLE
            and f.amount_at_risk > 0
        )
        if not subsumed:
            out.append(f)
            continue
        out.append(
            f.model_copy(
                update={
                    "direction": Direction.INFORMATIONAL,
                    "severity": Severity.INFO,
                    "amount_at_risk": Decimal("0"),
                    "explanation": (
                        f"{f.explanation} [Not added to the total: invoice "
                        f"{f.invoice_number} is already disputed in full as a duplicate, "
                        f"so this charge is inside that claim. It still matters if the "
                        f"vendor defends the invoice as legitimate.]"
                    ),
                    "evidence": {
                        **f.evidence,
                        "subsumed_by": "duplicate_invoice",
                        "original_amount_at_risk": str(f.amount_at_risk),
                    },
                }
            )
        )
    return out


def audit_many(
    pairs: Iterable[tuple[Contract, Sequence[Invoice]]],
    *,
    today: _dt.date | None = None,
) -> list[AuditReport]:
    """Audit several contracts, highest recoverable first."""
    reports = [audit(c, inv, today=today) for c, inv in pairs]
    return sorted(reports, key=lambda r: -r.recoverable)


def portfolio_summary(reports: Sequence[AuditReport]) -> dict:
    """Roll several reports into the numbers a CFO actually asks for."""
    by_rule: dict[str, dict] = defaultdict(lambda: {"count": 0, "amount": Decimal("0")})
    for r in reports:
        for f in r.findings:
            if f.direction is not Direction.RECOVERABLE:
                continue
            slot = by_rule[f.rule_id]
            slot["count"] += 1
            slot["amount"] += f.amount_at_risk

    return {
        "contracts": len(reports),
        "invoices": sum(r.invoices_examined for r in reports),
        "findings": sum(len(r.findings) for r in reports),
        "recoverable": str(money(sum((r.recoverable for r in reports), Decimal("0")))),
        "exposure": str(money(sum((r.exposure for r in reports), Decimal("0")))),
        "weighted_recoverable": str(
            money(sum((r.weighted_recoverable for r in reports), Decimal("0")))
        ),
        "by_rule": {
            rule_id: {"count": v["count"], "amount": str(money(v["amount"]))}
            for rule_id, v in sorted(
                by_rule.items(), key=lambda kv: -kv[1]["amount"]
            )
        },
    }
