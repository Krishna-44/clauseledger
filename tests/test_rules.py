"""Each rule, in isolation.

Two assertions per rule: it finds the money when the invoice breaches the term,
and it stays silent when the invoice complies. The second half matters more —
a checker that fires on clean invoices gets switched off within a week.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from clauseledger.engine import audit
from clauseledger.models import Direction, LineKind, ObligationKind as K, Severity
from tests.conftest import contract, invoice, line, ob

TODAY = dt.date(2026, 6, 30)


def run(contract_obj, invoices, *, today=TODAY, **kw):
    return audit(contract_obj, invoices, today=today, **kw)


def of(report, rule_id):
    return [f for f in report.findings if f.rule_id == rule_id]


def amount(report, rule_id) -> Decimal:
    return sum((f.amount_at_risk for f in of(report, rule_id)), Decimal("0"))


# --------------------------------------------------------------------------- #
# pricing
# --------------------------------------------------------------------------- #

class TestRateCap:
    CAP = ob(K.RATE_CAP, "4.2", sku="DVL-01", max_unit_price="1100", uom="tonne")

    def test_overcharge_is_qty_times_the_excess(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Dry van linehaul", sku="DVL-01", qty="100",
                       unit_price="1250", amount="125000"))])
        assert amount(r, "rate_cap") == Decimal("15000.00")
        assert of(r, "rate_cap")[0].severity is Severity.HIGH

    def test_silent_at_the_cap(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Dry van linehaul", sku="DVL-01", qty="100",
                       unit_price="1100", amount="110000"))])
        assert of(r, "rate_cap") == []

    def test_silent_below_the_cap(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Dry van linehaul", sku="DVL-01", qty="10",
                       unit_price="900", amount="9000"))])
        assert of(r, "rate_cap") == []

    def test_matches_on_description_when_there_is_no_sku(self):
        cap = ob(K.RATE_CAP, "4.2", description_match="linehaul", max_unit_price="1000")
        r = run(contract(cap), [invoice(
            "I1", line("L1", "Reefer linehaul", qty="5", unit_price="1200", amount="6000"))])
        assert amount(r, "rate_cap") == Decimal("1000.00")

    def test_ignores_an_unrelated_item(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Warehousing", sku="WHS-9", qty="1",
                       unit_price="9999", amount="9999"))])
        assert of(r, "rate_cap") == []

    def test_respects_the_obligation_window(self):
        expired = ob(K.RATE_CAP, "4.2", sku="DVL-01", max_unit_price="1100",
                     valid_to=dt.date(2026, 1, 31))
        r = run(contract(expired), [invoice(
            "I1", line("L1", "Dry van", sku="DVL-01", qty="10", unit_price="2000",
                       amount="20000"), issue_date=dt.date(2026, 3, 1))])
        assert of(r, "rate_cap") == []

    def test_cites_the_clause_and_quotes_the_contract(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Dry van", sku="DVL-01", qty="1", unit_price="1200",
                       amount="1200"))])
        f = of(r, "rate_cap")[0]
        assert f.clause_section == "4.2"
        assert f.clause_citation.startswith("§4.2")
        assert f.source_quote
        assert f.line_ids == ["L1"]


class TestEscalatorCap:
    ESC = ob(K.ESCALATOR_CAP, "4.5", max_pct="5")

    def _series(self, first: str, second: str):
        return [
            invoice("I1", line("L1", "Reefer linehaul", sku="RFL-02", qty="60",
                               unit_price=first, amount=str(Decimal(first) * 60)),
                    issue_date=dt.date(2026, 1, 10)),
            invoice("I2", line("L1", "Reefer linehaul", sku="RFL-02", qty="60",
                               unit_price=second, amount=str(Decimal(second) * 60)),
                    issue_date=dt.date(2026, 3, 10)),
        ]

    def test_claims_only_the_excess_over_the_permitted_rise(self):
        # 1420 -> 1560 is 9.86%; 5% permits 1491, so 69 x 60 is recoverable.
        r = run(contract(self.ESC), self._series("1420", "1560"))
        assert amount(r, "escalator_cap") == Decimal("4140.00")

    def test_silent_within_the_cap(self):
        r = run(contract(self.ESC), self._series("1000", "1040"))
        assert of(r, "escalator_cap") == []

    def test_silent_at_exactly_the_cap(self):
        r = run(contract(self.ESC), self._series("1000", "1050"))
        assert of(r, "escalator_cap") == []

    def test_a_price_decrease_is_not_an_escalation(self):
        r = run(contract(self.ESC), self._series("1500", "1200"))
        assert of(r, "escalator_cap") == []

    def test_needs_a_prior_price_to_compare_against(self):
        r = run(contract(self.ESC), [self._series("1420", "1560")[1]])
        assert of(r, "escalator_cap") == []


class TestPriceFreeze:
    FREEZE = ob(K.PRICE_FREEZE, "4.8", until=dt.date(2026, 6, 30),
                valid_to=dt.date(2026, 6, 30))

    def test_any_rise_inside_the_hold_is_claimable(self):
        r = run(contract(self.FREEZE), [
            invoice("I1", line("L1", "Widget", sku="W-1", qty="10", unit_price="100",
                               amount="1000"), issue_date=dt.date(2026, 2, 1)),
            invoice("I2", line("L1", "Widget", sku="W-1", qty="10", unit_price="110",
                               amount="1100"), issue_date=dt.date(2026, 4, 1)),
        ])
        assert amount(r, "price_freeze") == Decimal("100.00")

    def test_a_rise_after_the_hold_expires_is_allowed(self):
        r = run(contract(self.FREEZE), [
            invoice("I1", line("L1", "Widget", sku="W-1", qty="10", unit_price="100",
                               amount="1000"), issue_date=dt.date(2026, 2, 1)),
            invoice("I2", line("L1", "Widget", sku="W-1", qty="10", unit_price="110",
                               amount="1100"), issue_date=dt.date(2026, 9, 1)),
        ], today=dt.date(2026, 10, 1))
        assert of(r, "price_freeze") == []


class TestOffRateCard:
    CAP = ob(K.RATE_CAP, "4.2", sku="DVL-01", max_unit_price="1100")

    def test_an_unlisted_item_is_flagged_at_reduced_confidence(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Monthly technology fee", qty="1", unit_price="2500",
                       amount="2500"))])
        f = of(r, "off_rate_card")[0]
        assert f.amount_at_risk == Decimal("2500.00")
        # Unlisted does not mean unauthorised; a human decides.
        assert f.confidence == Decimal("0.5")
        assert f.severity is Severity.MEDIUM

    def test_a_listed_item_is_not_flagged(self):
        r = run(contract(self.CAP), [invoice(
            "I1", line("L1", "Dry van", sku="DVL-01", qty="1", unit_price="1000",
                       amount="1000"))])
        assert of(r, "off_rate_card") == []

    def test_a_blanket_cap_means_nothing_is_off_card(self):
        blanket = ob(K.RATE_CAP, "4.2", max_unit_price="99999")
        r = run(contract(blanket), [invoice(
            "I1", line("L1", "Anything at all", qty="1", unit_price="10", amount="10"))])
        assert of(r, "off_rate_card") == []


# --------------------------------------------------------------------------- #
# entitlements
# --------------------------------------------------------------------------- #

class TestSurcharge:
    FUEL = ob(K.SURCHARGE_ALLOWED, "7.1", code="FUEL", max_pct_of_base="4",
              valid_to=dt.date(2026, 3, 31))

    def _inv(self, number, sur_amount, *, code="FUEL", when=dt.date(2026, 2, 1)):
        return invoice(
            number,
            line("L1", "Linehaul", qty="100", unit_price="1000", amount="100000"),
            line("L2", f"{code.title()} surcharge", kind=LineKind.SURCHARGE,
                 amount=sur_amount, surcharge_code=code),
            issue_date=when,
        )

    def test_within_cap_and_window_is_clean(self):
        assert of(run(contract(self.FUEL), [self._inv("I1", "4000")]), "surcharge") == []

    def test_over_cap_claims_only_the_excess(self):
        r = run(contract(self.FUEL), [self._inv("I1", "5000")])
        assert amount(r, "surcharge") == Decimal("1000.00")

    def test_after_expiry_the_whole_surcharge_is_claimable(self):
        r = run(contract(self.FUEL), [self._inv("I1", "4000", when=dt.date(2026, 5, 1))])
        f = of(r, "surcharge")[0]
        assert f.amount_at_risk == Decimal("4000.00")
        assert "xpired" in f.title

    def test_an_unauthorised_code_is_claimed_in_full(self):
        r = run(contract(self.FUEL), [self._inv("I1", "1850", code="SECURITY")])
        f = of(r, "surcharge")[0]
        assert f.amount_at_risk == Decimal("1850.00")
        assert "nauthorised" in f.title

    def test_the_cap_base_excludes_other_surcharges_and_tax(self):
        # 4% of the 100,000 linehaul is 4,000 — the tax line must not inflate it.
        inv = invoice(
            "I1",
            line("L1", "Linehaul", qty="100", unit_price="1000", amount="100000"),
            line("L2", "Fuel surcharge", kind=LineKind.SURCHARGE, amount="4000",
                 surcharge_code="FUEL"),
            line("L3", "Tax", kind=LineKind.TAX, amount="18000"),
            issue_date=dt.date(2026, 2, 1),
        )
        assert of(run(contract(self.FUEL), [inv]), "surcharge") == []


class TestVolumeRebate:
    REBATE = ob(K.VOLUME_REBATE, "5.4", rebate_pct="3", threshold_qty="250",
                description_match="linehaul")

    def _invoices(self, qty_each: str, count: int = 2):
        return [
            invoice(f"I{i}", line("L1", "Dry van linehaul", sku="DVL-01",
                                  qty=qty_each, unit_price="1000",
                                  amount=str(Decimal(qty_each) * 1000)),
                    issue_date=dt.date(2026, i + 1, 1))
            for i in range(1, count + 1)
        ]

    def test_claims_the_rebate_once_the_threshold_is_passed(self):
        # 2 x 150 tonnes = 300 > 250; 3% of 300,000 is 9,000.
        r = run(contract(self.REBATE), self._invoices("150"))
        assert amount(r, "volume_rebate") == Decimal("9000.00")

    def test_silent_below_the_threshold(self):
        r = run(contract(self.REBATE), self._invoices("100"))
        assert of(r, "volume_rebate") == []

    def test_a_credit_already_given_reduces_the_claim(self):
        invs = self._invoices("150")
        invs[-1].lines.append(
            line("L9", "Volume rebate credit", kind=LineKind.CREDIT, amount="-4000"))
        r = run(contract(self.REBATE), invs)
        assert amount(r, "volume_rebate") == Decimal("5000.00")

    def test_a_full_credit_closes_the_claim(self):
        invs = self._invoices("150")
        invs[-1].lines.append(
            line("L9", "Volume rebate credit", kind=LineKind.CREDIT, amount="-9000"))
        assert of(run(contract(self.REBATE), invs), "volume_rebate") == []

    def test_scope_excludes_unrelated_lines(self):
        invs = self._invoices("100")  # 200 tonnes of linehaul: under threshold
        invs[0].lines.append(
            line("L2", "Pallet handling", qty="500", unit_price="2", amount="1000"))
        # The 500 pallets must not be added to a tonnage threshold.
        assert of(run(contract(self.REBATE), invs), "volume_rebate") == []


class TestSlaCredit:
    SLA = ob(K.SLA_CREDIT, "6.1", metric="on_time_pct", threshold="97", credit_pct="5")

    def _inv(self, observed: str, *, credit: str | None = None):
        lines = [line("L1", "Freight services", qty="1", unit_price="100000",
                      amount="100000")]
        if credit:
            lines.append(line("L2", "SLA service credit", kind=LineKind.CREDIT,
                              amount=credit))
        return invoice("I1", *lines, metrics={"on_time_pct": observed})

    def test_a_breach_earns_a_credit(self):
        r = run(contract(self.SLA), [self._inv("94.2")])
        assert amount(r, "sla_credit") == Decimal("5000.00")

    def test_meeting_the_target_earns_nothing(self):
        assert of(run(contract(self.SLA), [self._inv("97.0")]), "sla_credit") == []

    def test_a_credit_already_applied_reduces_the_claim(self):
        r = run(contract(self.SLA), [self._inv("94.2", credit="-2000")])
        assert amount(r, "sla_credit") == Decimal("3000.00")

    def test_no_metric_means_no_finding(self):
        # Silence here is honest: without the measurement there is no breach to
        # assert, and inventing one would be a fabricated claim.
        inv = invoice("I1", line("L1", "Freight", qty="1", unit_price="100", amount="100"))
        assert of(run(contract(self.SLA), [inv]), "sla_credit") == []

    def test_the_metric_label_is_human_readable(self):
        f = of(run(contract(self.SLA), [self._inv("94.2")]), "sla_credit")[0]
        assert "on_time_pct" not in f.title
        assert "On-time delivery" in f.title


class TestMinCommitment:
    COMMIT = ob(K.MIN_COMMITMENT, "9.3", amount="650000", period="annual")

    def _spend(self, total: str, when=dt.date(2026, 3, 1)):
        return [invoice("I1", line("L1", "Services", qty="1", unit_price=total,
                                   amount=total), issue_date=when)]

    def test_judged_on_pace_not_on_raw_total(self):
        # Half a year in with half the commitment spent is on track, even though
        # raw spend is far below the annual number.
        c = contract(self.COMMIT, effective_from=dt.date(2026, 1, 1),
                     effective_to=dt.date(2026, 12, 31))
        assert of(run(c, self._spend("330000"), today=dt.date(2026, 6, 30)),
                  "min_commitment") == []

    def test_a_shortfall_is_reported_as_a_projection(self):
        c = contract(self.COMMIT, effective_from=dt.date(2026, 1, 1),
                     effective_to=dt.date(2026, 12, 31))
        r = run(c, self._spend("100000"), today=dt.date(2026, 6, 30))
        f = of(r, "min_commitment")[0]
        assert f.direction is Direction.EXPOSURE
        # ~181/365 elapsed; 100k projects to ~201k, about 449k short.
        assert Decimal("430000") < f.amount_at_risk < Decimal("460000")
        assert f.evidence["period_elapsed_pct"] == "49"

    def test_exceeding_the_commitment_is_silent(self):
        c = contract(self.COMMIT, effective_from=dt.date(2026, 1, 1),
                     effective_to=dt.date(2026, 12, 31))
        assert of(run(c, self._spend("700000"), today=dt.date(2026, 12, 31)),
                  "min_commitment") == []

    def test_falls_back_to_a_plain_comparison_without_dates(self):
        c = contract(self.COMMIT, effective_from=None, effective_to=None)
        r = run(c, self._spend("100000"))
        f = of(r, "min_commitment")[0]
        assert f.amount_at_risk == Decimal("550000.00")
        assert "raw comparison" in f.explanation


# --------------------------------------------------------------------------- #
# hygiene
# --------------------------------------------------------------------------- #

class TestLineMath:
    def test_catches_an_inflated_line_total(self):
        r = run(contract(), [invoice(
            "I1", line("L1", "Expedited handling", qty="3", unit_price="240",
                       amount="920"))])
        assert amount(r, "line_math") == Decimal("200.00")

    def test_an_error_in_our_favour_is_reported_but_not_claimed(self):
        r = run(contract(), [invoice(
            "I1", line("L1", "Handling", qty="3", unit_price="240", amount="520"))])
        f = of(r, "line_math")[0]
        assert f.direction is Direction.INFORMATIONAL
        assert f.amount_at_risk == Decimal("0")

    def test_correct_arithmetic_is_silent(self):
        r = run(contract(), [invoice(
            "I1", line("L1", "Handling", qty="3", unit_price="240", amount="720"))])
        assert of(r, "line_math") == []

    def test_rounding_within_tolerance_is_silent(self):
        r = run(contract(), [invoice(
            "I1", line("L1", "Handling", qty="3", unit_price="240", amount="720.01"))])
        assert of(r, "line_math") == []

    def test_catches_a_stated_total_that_disagrees_with_the_lines(self):
        r = run(contract(), [invoice(
            "I1", line("L1", "Handling", qty="1", unit_price="100", amount="100"),
            stated_total="150")])
        assert amount(r, "line_math") == Decimal("50.00")

    def test_a_flat_charge_with_no_unit_price_is_not_arithmetic(self):
        r = run(contract(), [invoice(
            "I1", line("L1", "Admin fee", unit_price="0", amount="75"))])
        assert of(r, "line_math") == []


class TestDuplicateInvoice:
    def _pair(self, n1: str, n2: str, when2=dt.date(2026, 3, 5)):
        mk = lambda n, d: invoice(
            n, line("L1", "Monthly fee", qty="1", unit_price="2500", amount="2500"),
            issue_date=d)
        a, b = mk(n1, dt.date(2026, 2, 20)), mk(n2, when2)
        b.id = "inv-dup"
        return [a, b]

    def test_a_reused_number_is_claimed_in_full(self):
        r = run(contract(), self._pair("INV-100", "INV-100"))
        f = of(r, "duplicate_invoice")[0]
        assert f.amount_at_risk == Decimal("2500.00")
        assert f.severity is Severity.HIGH

    def test_the_vendors_own_casing_is_quoted_back(self):
        r = run(contract(), self._pair("INV-100", "INV-100"))
        assert "INV-100" in of(r, "duplicate_invoice")[0].title

    def test_distinct_numbers_on_distinct_dates_are_fine(self):
        assert of(run(contract(), self._pair("INV-100", "INV-101")),
                  "duplicate_invoice") == []

    def test_an_identical_invoice_under_a_new_number_is_probable_only(self):
        r = run(contract(), self._pair("INV-100", "INV-101", when2=dt.date(2026, 2, 20)))
        f = of(r, "duplicate_invoice")[0]
        assert f.confidence == Decimal("0.6")
        assert f.severity is Severity.MEDIUM


class TestUomBasis:
    BASIS = ob(K.UOM_BASIS, "8.1", sku="RESI", uom="stop")

    def test_a_different_unit_flags_the_line_for_re_rating(self):
        r = run(contract(self.BASIS), [invoice(
            "I1", line("L1", "Residential delivery", sku="RESI", qty="12",
                       unit_price="45", amount="540", uom="shipment"))])
        f = of(r, "uom_basis")[0]
        assert f.amount_at_risk == Decimal("540.00")
        assert f.confidence == Decimal("0.5")

    def test_the_contracted_unit_is_silent(self):
        r = run(contract(self.BASIS), [invoice(
            "I1", line("L1", "Residential delivery", sku="RESI", qty="12",
                       unit_price="45", amount="540", uom="stop"))])
        assert of(r, "uom_basis") == []

    def test_case_and_spacing_do_not_matter(self):
        r = run(contract(self.BASIS), [invoice(
            "I1", line("L1", "Residential delivery", sku="RESI", qty="1",
                       unit_price="45", amount="45", uom=" STOP "))])
        assert of(r, "uom_basis") == []

    def test_a_conversion_factor_computes_the_real_overcharge(self):
        basis = ob(K.UOM_BASIS, "8.1", sku="FRT", uom="tonne", units_per="1000")
        r = run(contract(basis), [invoice(
            "I1", line("L1", "Freight", sku="FRT", qty="2000", unit_price="1",
                       amount="2000", uom="kg"))])
        f = of(r, "uom_basis")[0]
        assert f.amount_at_risk == Decimal("1998.00")
        assert f.severity is Severity.HIGH

    def test_a_line_with_no_unit_is_not_guessed_at(self):
        r = run(contract(self.BASIS), [invoice(
            "I1", line("L1", "Residential delivery", sku="RESI", qty="1",
                       unit_price="45", amount="45"))])
        assert of(r, "uom_basis") == []


class TestTaxRate:
    TAX = ob(K.TAX_RATE, "11.2", expected_pct="8.5")

    def _inv(self, tax_amount: str):
        return invoice(
            "I1",
            line("L1", "Freight", qty="1", unit_price="100000", amount="100000"),
            line("L2", "Sales tax", kind=LineKind.TAX, amount=tax_amount),
        )

    def test_overcharged_tax_is_recoverable(self):
        r = run(contract(self.TAX), [self._inv("10000")])
        f = of(r, "tax_rate")[0]
        assert f.amount_at_risk == Decimal("1500.00")
        assert f.direction is Direction.RECOVERABLE

    def test_undercharged_tax_is_our_exposure_not_a_saving(self):
        r = run(contract(self.TAX), [self._inv("5000")])
        f = of(r, "tax_rate")[0]
        assert f.direction is Direction.EXPOSURE
        assert f.amount_at_risk == Decimal("3500.00")

    def test_the_correct_rate_is_silent(self):
        assert of(run(contract(self.TAX), [self._inv("8500")]), "tax_rate") == []

    def test_cent_level_rounding_is_not_a_finding(self):
        # Real billing engines round tax per line; 20 cents on 8,500 is arithmetic.
        assert of(run(contract(self.TAX), [self._inv("8500.20")]), "tax_rate") == []

    def test_an_invoice_with_no_tax_line_is_not_judged(self):
        inv = invoice("I1", line("L1", "Freight", qty="1", unit_price="100",
                                 amount="100"))
        assert of(run(contract(self.TAX), [inv]), "tax_rate") == []


# --------------------------------------------------------------------------- #
# terms
# --------------------------------------------------------------------------- #

class TestPaymentDiscount:
    DISC = ob(K.PAYMENT_DISCOUNT, "9.2", pct="2", within_days="10")

    def _inv(self, *, paid=None, discount=None):
        lines = [line("L1", "Freight", qty="1", unit_price="100000", amount="100000")]
        if discount:
            lines.append(line("L2", "Early payment discount", kind=LineKind.DISCOUNT,
                              amount=discount))
        return invoice("I1", *lines, issue_date=dt.date(2026, 1, 17), paid_date=paid)

    def test_paid_in_time_but_not_deducted_is_claimable(self):
        r = run(contract(self.DISC), [self._inv(paid=dt.date(2026, 1, 25))])
        f = of(r, "payment_discount")[0]
        assert f.amount_at_risk == Decimal("2000.00")
        assert f.direction is Direction.RECOVERABLE

    def test_paid_late_earns_nothing(self):
        assert of(run(contract(self.DISC), [self._inv(paid=dt.date(2026, 2, 20))]),
                  "payment_discount") == []

    def test_a_discount_already_taken_closes_it(self):
        assert of(run(contract(self.DISC),
                      [self._inv(paid=dt.date(2026, 1, 25), discount="-2000")]),
                  "payment_discount") == []

    def test_a_partial_discount_leaves_the_balance_claimable(self):
        r = run(contract(self.DISC),
                [self._inv(paid=dt.date(2026, 1, 25), discount="-500")])
        assert amount(r, "payment_discount") == Decimal("1500.00")

    def test_still_payable_inside_the_window_is_an_opportunity_not_a_claim(self):
        r = run(contract(self.DISC), [self._inv()], today=dt.date(2026, 1, 20))
        f = of(r, "payment_discount")[0]
        assert f.direction is Direction.INFORMATIONAL
        assert f.amount_at_risk == Decimal("0")
        assert f.evidence["days_remaining"] == 7

    def test_unpaid_and_past_the_window_is_simply_gone(self):
        assert of(run(contract(self.DISC), [self._inv()], today=dt.date(2026, 3, 1)),
                  "payment_discount") == []


class TestNoticePeriod:
    RENEWAL = ob(K.NOTICE_PERIOD, "12.3", days="90", purpose="renewal")
    PRICE = ob(K.NOTICE_PERIOD, "4.5", days="30", purpose="price_change")

    def _contract(self, *obs, auto=True):
        return contract(*obs, effective_from=dt.date(2026, 1, 1),
                        effective_to=dt.date(2026, 12, 31), auto_renews=auto)

    def _inv(self):
        return [invoice("I1", line("L1", "Freight", qty="1", unit_price="50000",
                                   amount="50000"),
                        period=(dt.date(2026, 1, 1), dt.date(2026, 1, 31)))]

    def test_a_closed_window_on_an_auto_renewing_contract_is_high_severity(self):
        r = run(self._contract(self.RENEWAL), self._inv(), today=dt.date(2026, 11, 27))
        f = of(r, "notice_period")[0]
        assert f.severity is Severity.HIGH
        assert f.direction is Direction.EXPOSURE

    def test_a_renewal_commitment_is_context_not_a_claim(self):
        # Another term of service is a commitment, not money lost. Quoting a
        # year of spend as "at risk" would dwarf every real finding.
        r = run(self._contract(self.RENEWAL), self._inv(), today=dt.date(2026, 11, 27))
        f = of(r, "notice_period")[0]
        assert f.amount_at_risk == Decimal("0")
        assert "committed_value_next_term" in f.evidence

    def test_an_approaching_deadline_warns_in_advance(self):
        r = run(self._contract(self.RENEWAL), self._inv(), today=dt.date(2026, 9, 20))
        f = of(r, "notice_period")[0]
        assert f.severity is Severity.MEDIUM
        assert "2026-10-02" in f.evidence["notice_deadline"]

    def test_silent_long_before_the_deadline(self):
        assert of(run(self._contract(self.RENEWAL), self._inv(),
                      today=dt.date(2026, 3, 1)), "notice_period") == []

    def test_a_rate_change_notice_is_not_a_renewal_alarm(self):
        r = run(self._contract(self.PRICE), self._inv(), today=dt.date(2026, 11, 27))
        assert of(r, "notice_period") == []
        assert any("rate changes" in s for s in r.skipped)

    def test_no_term_end_means_no_deadline_to_miss(self):
        c = contract(self.RENEWAL, effective_from=dt.date(2026, 1, 1), effective_to=None)
        assert of(run(c, self._inv(), today=dt.date(2026, 11, 27)), "notice_period") == []

    def test_annualisation_uses_the_service_period_not_the_issue_dates(self):
        # Four monthly invoices issued mid-month span 88 days by issue date but
        # bill 120 days of service. Dividing by the shorter span inflates the
        # annual figure by nearly half.
        invs = [
            invoice(f"I{m}", line("L1", "Freight", qty="1", unit_price="10000",
                                  amount="10000"),
                    issue_date=dt.date(2026, m, 17),
                    period=(dt.date(2026, m, 1),
                            dt.date(2026, m, 28 if m == 2 else 30)))
            for m in (1, 2, 3, 4)
        ]
        r = run(self._contract(self.RENEWAL), invs, today=dt.date(2026, 11, 27))
        committed = Decimal(of(r, "notice_period")[0].evidence["committed_value_next_term"])
        # 40,000 over ~120 days annualises to ~121,000, not ~166,000.
        assert Decimal("115000") < committed < Decimal("128000")


class TestEveryRuleIsExercised:
    """Guard against a rule being added with no test to hold it honest."""

    def test_all_registered_rules_appear_in_this_module(self):
        import re
        from pathlib import Path

        from clauseledger.rules import all_rules

        source = Path(__file__).read_text()
        quoted = set(re.findall(r'"([a-z_]+)"', source))
        missing = [r.id for r in all_rules() if r.id not in quoted]
        assert not missing, f"rules with no assertions here: {missing}"
