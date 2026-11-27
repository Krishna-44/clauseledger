"""Orchestration: suppression, subsumption, and surviving a broken rule."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from clauseledger.engine import RuleFailure, audit, audit_many, portfolio_summary
from clauseledger.models import Direction, LineKind, ObligationKind as K, Severity
from clauseledger.rules import Rule, RuleContext
from tests.conftest import contract, invoice, line, ob

TODAY = dt.date(2026, 6, 30)


class TestOverlapSuppression:
    """Two arguments for one overcharge is one claim, not two."""

    def _report(self, **kw):
        c = contract(
            ob(K.RATE_CAP, "4.2", sku="DVL-01", max_unit_price="1100"),
            ob(K.ESCALATOR_CAP, "4.5", max_pct="5"),
        )
        invs = [
            invoice("I1", line("L1", "Dry van", sku="DVL-01", qty="100",
                               unit_price="1100", amount="110000"),
                    issue_date=dt.date(2026, 1, 10)),
            invoice("I2", line("L1", "Dry van", sku="DVL-01", qty="100",
                               unit_price="1250", amount="125000"),
                    issue_date=dt.date(2026, 3, 10)),
        ]
        return audit(c, invs, today=TODAY, **kw)

    def test_both_rules_do_fire(self):
        raw = self._report(suppress_overlaps=False)
        ids = {f.rule_id for f in raw.findings}
        assert {"rate_cap", "escalator_cap"} <= ids

    def test_only_the_stronger_claim_counts(self):
        # Rate cap claims 15,000; the escalator claims 9,500 on the same line.
        assert self._report().recoverable == Decimal("15000.00")

    def test_the_weaker_claim_is_kept_as_a_fallback(self):
        rep = self._report()
        demoted = [f for f in rep.findings if f.rule_id == "escalator_cap"]
        assert len(demoted) == 1
        assert demoted[0].direction is Direction.INFORMATIONAL
        assert demoted[0].amount_at_risk == Decimal("0")
        assert demoted[0].evidence["superseded_by"] == "rate_cap"
        assert demoted[0].evidence["original_amount_at_risk"] == "9500.00"

    def test_the_fallback_explains_why_it_was_not_counted(self):
        demoted = [f for f in self._report().findings if f.rule_id == "escalator_cap"][0]
        assert "Not added to the total" in demoted.explanation

    def test_suppression_can_be_turned_off_for_inspection(self):
        assert self._report(suppress_overlaps=False).recoverable == Decimal("24500.00")

    def test_different_dimensions_are_additive(self):
        # A dead surcharge and a rate overcharge are separate money.
        c = contract(
            ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="100"),
            ob(K.SURCHARGE_ALLOWED, "7.1", code="FUEL", max_pct_of_base="4",
               valid_to=dt.date(2026, 1, 31)),
        )
        inv = invoice(
            "I1",
            line("L1", "Thing", sku="X", qty="10", unit_price="150", amount="1500"),
            line("L2", "Fuel surcharge", kind=LineKind.SURCHARGE, amount="200",
                 surcharge_code="FUEL"),
            issue_date=dt.date(2026, 3, 1),
        )
        assert audit(c, [inv], today=TODAY).recoverable == Decimal("700.00")


class TestDuplicateSubsumption:
    """A duplicate invoice is disputed whole; its line errors are inside that."""

    def _report(self):
        c = contract(ob(K.RATE_CAP, "4.2", sku="DVL-01", max_unit_price="1100"))
        mk = lambda inv_id, d: invoice(
            "INV-9",
            line("L1", "Dry van", sku="DVL-01", qty="10", unit_price="1200",
                 amount="12000"),
            issue_date=d)
        a, b = mk("a", dt.date(2026, 2, 1)), mk("b", dt.date(2026, 3, 1))
        b.id = "inv-dup"
        return audit(c, [a, b], today=TODAY)

    def test_the_duplicate_is_claimed_in_full(self):
        rep = self._report()
        dup = [f for f in rep.findings if f.rule_id == "duplicate_invoice"][0]
        assert dup.amount_at_risk == Decimal("12000.00")

    def test_line_claims_on_the_duplicate_are_not_added_on_top(self):
        rep = self._report()
        on_dup = [f for f in rep.findings
                  if f.invoice_id == "inv-dup" and f.rule_id == "rate_cap"]
        assert len(on_dup) == 1
        assert on_dup[0].direction is Direction.INFORMATIONAL
        assert on_dup[0].evidence["subsumed_by"] == "duplicate_invoice"

    def test_the_original_invoice_is_still_audited_normally(self):
        rep = self._report()
        on_original = [f for f in rep.findings
                       if f.invoice_id == "inv-INV-9" and f.rule_id == "rate_cap"]
        assert on_original[0].direction is Direction.RECOVERABLE
        assert on_original[0].amount_at_risk == Decimal("1000.00")

    def test_the_total_is_the_duplicate_plus_the_originals_overcharge(self):
        assert self._report().recoverable == Decimal("13000.00")

    def test_the_subsumed_note_says_it_still_matters(self):
        rep = self._report()
        sub = [f for f in rep.findings if f.evidence.get("subsumed_by")][0]
        assert "defends the invoice" in sub.explanation


class TestRuleIsolation:
    class Exploding(Rule):
        id = "exploding"
        title = "Always raises"
        consumes = None
        dimension = "boom"

        def run(self, ctx: RuleContext):
            raise RuntimeError("deliberate")
            yield  # pragma: no cover

    class Fine(Rule):
        id = "fine"
        title = "Always finds something"
        consumes = None
        dimension = "fine"

        def run(self, ctx: RuleContext):
            yield ctx.finding(rule_id=self.id, title="found", severity=Severity.LOW,
                              explanation="e", amount_at_risk="5")

    def _inv(self):
        return [invoice("I1", line("L1", "x", qty="1", unit_price="1", amount="1"))]

    def test_a_broken_rule_does_not_void_the_audit(self):
        rep = audit(contract(), self._inv(), today=TODAY,
                    rules=[self.Exploding(), self.Fine()])
        assert rep.recoverable == Decimal("5.00")
        assert "fine" in rep.rules_run

    def test_the_failure_is_recorded_not_hidden(self):
        rep = audit(contract(), self._inv(), today=TODAY,
                    rules=[self.Exploding(), self.Fine()])
        assert any("exploding" in s and "RuntimeError" in s for s in rep.skipped)
        assert "exploding" not in rep.rules_run

    def test_strict_mode_surfaces_the_error_for_development(self):
        with pytest.raises(RuleFailure):
            audit(contract(), self._inv(), today=TODAY,
                  rules=[self.Exploding()], strict=True)


class TestSkipReporting:
    def test_a_missing_clause_is_reported_as_unchecked(self):
        rep = audit(contract(ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="1")),
                    [invoice("I1", line("L1", "x", qty="1", unit_price="1", amount="1"))],
                    today=TODAY)
        assert any("sla_credit" in s for s in rep.skipped)
        assert "sla_credit" not in rep.rules_run

    def test_no_invoices_means_invoice_rules_are_skipped_not_passed(self):
        # Silence must never be mistaken for a clean bill of health.
        rep = audit(contract(ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="1")),
                    [], today=TODAY)
        assert rep.findings == []
        assert any("no invoices" in s for s in rep.skipped)

    def test_findings_come_back_sorted_by_severity_then_size(self):
        c = contract(
            ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="100"),
            ob(K.TAX_RATE, "11.2", expected_pct="10"),
        )
        inv = invoice(
            "I1",
            line("L1", "Thing", sku="X", qty="10", unit_price="200", amount="2000"),
            line("L2", "Tax", kind=LineKind.TAX, amount="500"),
        )
        sev = [f.severity.rank for f in audit(c, [inv], today=TODAY).findings]
        assert sev == sorted(sev)


class TestPortfolio:
    def _pair(self, cap: str, billed: str, name: str):
        c = contract(ob(K.RATE_CAP, "4.2", sku="X", max_unit_price=cap),
                     counterparty=name, id=f"C-{name}")
        inv = invoice("I1", line("L1", "Thing", sku="X", qty="10",
                                 unit_price=billed, amount=str(Decimal(billed) * 10)))
        return c, [inv]

    def test_audit_many_ranks_by_recoverable(self):
        reports = audit_many(
            [self._pair("100", "110", "Small"), self._pair("100", "200", "Big")],
            today=TODAY,
        )
        assert [r.counterparty for r in reports] == ["Big", "Small"]

    def test_summary_rolls_up_totals_and_groups_by_rule(self):
        reports = audit_many(
            [self._pair("100", "110", "A"), self._pair("100", "200", "B")],
            today=TODAY,
        )
        s = portfolio_summary(reports)
        assert s["contracts"] == 2
        assert s["invoices"] == 2
        assert Decimal(s["recoverable"]) == Decimal("1100.00")
        assert s["by_rule"]["rate_cap"]["count"] == 2

    def test_summary_of_nothing_is_zero_not_an_error(self):
        s = portfolio_summary([])
        assert s["contracts"] == 0
        assert Decimal(s["recoverable"]) == Decimal("0")


class TestDeterminism:
    def test_the_same_documents_always_give_the_same_report(self):
        c = contract(ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="100"))
        invs = [invoice("I1", line("L1", "Thing", sku="X", qty="3", unit_price="150",
                                   amount="450"))]
        a = audit(c, invs, today=TODAY)
        b = audit(c, invs, today=TODAY)
        assert [f.model_dump(exclude={"evidence"}) for f in a.findings] == \
               [f.model_dump(exclude={"evidence"}) for f in b.findings]
        assert a.recoverable == b.recoverable

    def test_invoice_order_does_not_change_the_outcome(self):
        c = contract(ob(K.ESCALATOR_CAP, "4.5", max_pct="5"))
        a = invoice("I1", line("L1", "T", sku="X", qty="10", unit_price="100",
                               amount="1000"), issue_date=dt.date(2026, 1, 1))
        b = invoice("I2", line("L1", "T", sku="X", qty="10", unit_price="200",
                               amount="2000"), issue_date=dt.date(2026, 2, 1))
        assert audit(c, [a, b], today=TODAY).recoverable == \
               audit(c, [b, a], today=TODAY).recoverable
