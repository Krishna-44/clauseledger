"""Money, arithmetic and ordering."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from clauseledger.models import (
    AuditReport,
    Direction,
    Finding,
    LineKind,
    MissingObligationParams,
    ObligationKind,
    Severity,
    money,
    pct,
)
from tests.conftest import invoice, line, ob


class TestMoney:
    def test_float_does_not_leak_binary_error(self):
        # 0.1 + 0.2 must be 0.30, not 0.30000000000000004. An auditor that
        # cannot add is not an auditor.
        assert money(0.1) + money(0.2) == Decimal("0.30")

    def test_rounds_half_up_not_bankers(self):
        assert money("2.345") == Decimal("2.35")
        assert money("2.355") == Decimal("2.36")

    @pytest.mark.parametrize("raw,expected", [
        ("1250", "1250.00"), (1250, "1250.00"), (Decimal("3.333"), "3.33"),
    ])
    def test_accepts_many_input_types(self, raw, expected):
        assert money(raw) == Decimal(expected)

    def test_pct_keeps_four_places(self):
        assert pct("8.5") == Decimal("8.5000")


class TestInvoiceLine:
    def test_expected_amount_multiplies(self):
        assert line("L1", "x", qty="3", unit_price="240").expected_amount() == Decimal("720.00")

    def test_amount_may_disagree_with_expected(self):
        ln = line("L1", "x", qty="3", unit_price="240", amount="920")
        assert ln.expected_amount() == Decimal("720.00")
        assert ln.amount == Decimal("920")


class TestInvoice:
    def test_subtotal_excludes_tax_by_default(self):
        inv = invoice(
            "I1",
            line("L1", "goods", amount="100"),
            line("L2", "tax", kind=LineKind.TAX, amount="18"),
        )
        assert inv.subtotal() == Decimal("100.00")
        assert inv.computed_total() == Decimal("118.00")

    def test_covers_falls_back_to_issue_date(self):
        inv = invoice("I1", line("L1", "x"), issue_date=dt.date(2026, 5, 4))
        assert inv.covers() == (dt.date(2026, 5, 4), dt.date(2026, 5, 4))

    def test_covers_prefers_service_period(self):
        inv = invoice("I1", line("L1", "x"),
                      period=(dt.date(2026, 5, 1), dt.date(2026, 5, 31)))
        assert inv.covers() == (dt.date(2026, 5, 1), dt.date(2026, 5, 31))

    def test_of_kind_filters(self):
        inv = invoice("I1", line("L1", "a"),
                      line("L2", "b", kind=LineKind.SURCHARGE, amount="5"))
        assert [l.id for l in inv.of_kind(LineKind.SURCHARGE)] == ["L2"]


class TestObligation:
    def test_require_returns_params(self):
        o = ob(ObligationKind.RATE_CAP, max_unit_price="1100")
        assert o.require("max_unit_price") == ("1100",)

    def test_require_names_what_is_missing(self):
        o = ob(ObligationKind.SLA_CREDIT, metric="uptime_pct")
        with pytest.raises(MissingObligationParams) as exc:
            o.require("metric", "threshold", "credit_pct")
        assert "threshold" in str(exc.value)
        assert "credit_pct" in str(exc.value)
        assert "metric" not in str(exc.value).split("params:")[1]

    def test_active_on_respects_window(self):
        o = ob(ObligationKind.SURCHARGE_ALLOWED,
               valid_from=dt.date(2026, 1, 1), valid_to=dt.date(2026, 3, 31))
        assert o.active_on(dt.date(2026, 2, 1))
        assert not o.active_on(dt.date(2026, 4, 1))
        assert not o.active_on(dt.date(2025, 12, 31))

    def test_open_window_is_always_active(self):
        assert ob(ObligationKind.RATE_CAP).active_on(dt.date(2099, 1, 1))


class TestFinding:
    def test_weighted_amount_discounts_by_confidence(self):
        f = Finding(rule_id="r", title="t", severity=Severity.HIGH, explanation="e",
                    amount_at_risk="1000", confidence="0.5")
        assert f.weighted_amount == Decimal("500.00")

    def test_sort_key_orders_by_severity_then_size(self):
        big_low = Finding(rule_id="r", title="t", severity=Severity.LOW,
                          explanation="e", amount_at_risk="9000")
        small_high = Finding(rule_id="r", title="t", severity=Severity.HIGH,
                             explanation="e", amount_at_risk="10")
        assert sorted([big_low, small_high], key=lambda f: f.sort_key())[0] is small_high


class TestAuditReport:
    def _report(self):
        return AuditReport(
            contract_id="C", counterparty="V",
            findings=[
                Finding(rule_id="a", title="t", severity=Severity.HIGH, explanation="e",
                        direction=Direction.RECOVERABLE, amount_at_risk="100",
                        confidence="0.5"),
                Finding(rule_id="b", title="t", severity=Severity.MEDIUM, explanation="e",
                        direction=Direction.EXPOSURE, amount_at_risk="40"),
                Finding(rule_id="c", title="t", severity=Severity.INFO, explanation="e",
                        direction=Direction.INFORMATIONAL, amount_at_risk="999"),
            ],
        )

    def test_recoverable_counts_only_recoverable(self):
        assert self._report().recoverable == Decimal("100.00")

    def test_exposure_is_separate_from_recoverable(self):
        assert self._report().exposure == Decimal("40.00")

    def test_informational_is_excluded_from_both(self):
        r = self._report()
        assert Decimal("999") not in (r.recoverable, r.exposure)

    def test_weighted_applies_confidence(self):
        assert self._report().weighted_recoverable == Decimal("50.00")
