"""The bundled sample, pinned.

This is the figure quoted in the README, so it is asserted here. If a change to
a rule moves the headline number, this test fails and the README gets updated
with it rather than drifting quietly out of date.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest

from clauseledger.engine import audit
from clauseledger.extract import build_contract
from clauseledger.models import Invoice

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = ROOT / "samples" / "contracts" / "northwind_logistics.md"
INVOICES = ROOT / "samples" / "invoices"
AS_AT = dt.date(2026, 11, 27)

pytestmark = pytest.mark.skipif(
    not CONTRACT.exists(), reason="sample data not present in this checkout"
)


@pytest.fixture(scope="module")
def report():
    contract = build_contract(
        CONTRACT.read_text(),
        contract_id="NWL-2026",
        counterparty="Northwind Logistics Inc.",
        title="Master Services Agreement — Road Freight",
        currency="USD",
    )
    invoices = [Invoice(**json.loads(p.read_text())) for p in sorted(INVOICES.glob("*.json"))]
    return contract, invoices, audit(contract, invoices, today=AS_AT)


class TestSampleContract:
    def test_term_and_renewal_are_read_from_the_text(self, report):
        contract, _, _ = report
        assert contract.effective_from == dt.date(2026, 1, 1)
        assert contract.effective_to == dt.date(2026, 12, 31)
        assert contract.auto_renews is True

    def test_every_substantive_clause_is_segmented(self, report):
        contract, _, _ = report
        sections = {c.section for c in contract.clauses}
        assert {"4.2", "4.5", "5.4", "6.1", "7.1", "8.1", "9.2", "9.3", "11.2",
                "12.3"} <= sections

    def test_all_eleven_obligation_kinds_that_apply_are_found(self, report):
        contract, _, _ = report
        found = {o.kind.value for o in contract.obligations}
        assert found == {
            "rate_cap", "uom_basis", "escalator_cap", "volume_rebate", "sla_credit",
            "surcharge_allowed", "payment_discount", "min_commitment", "tax_rate",
            "notice_period",
        }

    def test_the_fuel_surcharge_expiry_is_captured(self, report):
        contract, _, _ = report
        fuel = next(o for o in contract.obligations
                    if o.params.get("code") == "FUEL")
        assert fuel.valid_to == dt.date(2026, 3, 31)


class TestSampleInvoices:
    def test_every_invoice_is_internally_consistent(self, report):
        _, invoices, _ = report
        # Any arithmetic finding must be the one deliberately planted, not an
        # accident in the fixture.
        for inv in invoices:
            assert inv.stated_total == inv.computed_total(), inv.number

    def test_six_invoices_are_bundled(self, report):
        _, invoices, _ = report
        assert len(invoices) == 6


class TestSampleAudit:
    #: Pinned headline figures. Quoted in the README.
    RECOVERABLE = Decimal("59587.25")
    WEIGHTED = Decimal("48259.74")
    EXPOSURE = Decimal("87483.17")

    def test_headline_recoverable_is_pinned(self, report):
        assert report[2].recoverable == self.RECOVERABLE

    def test_confidence_weighted_total_is_pinned(self, report):
        assert report[2].weighted_recoverable == self.WEIGHTED

    def test_exposure_is_pinned(self, report):
        assert report[2].exposure == self.EXPOSURE

    def test_the_weighted_total_never_exceeds_the_headline(self, report):
        rep = report[2]
        assert rep.weighted_recoverable <= rep.recoverable

    @pytest.mark.parametrize("rule_id,expected", [
        # 15,000 dry van + 8,400 reefer + 300 accessorial
        ("rate_cap", Decimal("23700.00")),
        ("volume_rebate", Decimal("14580.00")),
        ("surcharge", Decimal("6030.00")),       # 4,180 expired + 1,850 unauthorised
        ("sla_credit", Decimal("5252.00")),
        ("duplicate_invoice", Decimal("2712.50")),
        ("payment_discount", Decimal("2627.20")),
        ("off_rate_card", Decimal("2500.00")),   # the duplicate's copy is subsumed
        ("tax_rate", Decimal("1445.55")),
        ("uom_basis", Decimal("540.00")),
        ("line_math", Decimal("200.00")),
    ])
    def test_each_rule_recovers_what_it_should(self, report, rule_id, expected):
        got = sum(
            (f.amount_at_risk for f in report[2].findings if f.rule_id == rule_id),
            Decimal("0"),
        )
        assert got == expected

    def test_the_escalator_claims_are_superseded_by_the_rate_cap(self, report):
        # Both describe the same overcharge; only the larger is counted.
        esc = [f for f in report[2].findings if f.rule_id == "escalator_cap"]
        assert len(esc) == 2
        assert all(f.evidence.get("superseded_by") == "rate_cap" for f in esc)
        assert all(f.amount_at_risk == Decimal("0") for f in esc)

    def test_the_rate_change_notice_does_not_fire_a_renewal_alarm(self, report):
        notices = [f for f in report[2].findings if f.rule_id == "notice_period"]
        assert len(notices) == 1
        assert notices[0].clause_section == "12.3"

    def test_claims_sum_exactly_to_the_headline(self, report):
        rep = report[2]
        claimed = sum(
            (f.amount_at_risk for f in rep.findings if f.direction.value == "recoverable"),
            Decimal("0"),
        )
        assert claimed == rep.recoverable

    def test_every_claim_cites_a_clause_or_an_invoice(self, report):
        # Nothing may be asserted without a place to look it up. Portfolio-level
        # findings such as the rebate and the spend commitment span invoices, so
        # they cite the clause instead of a single document.
        for f in report[2].findings:
            if f.amount_at_risk <= 0:
                continue
            assert f.clause_citation or f.invoice_number, f.rule_id
            assert f.explanation
            assert f.recommended_action
