"""Reading contracts.

These tests are the honest record of what the pattern extractor can and cannot
do. Where it misses, the test says so explicitly rather than being omitted.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pytest

from clauseledger.extract import (
    LLMExtractor,
    PatternExtractor,
    TermSheet,
    build_contract,
    parse_clauses,
    parse_date,
    parse_number,
)
from clauseledger.models import ObligationKind


def kinds(text: str) -> dict[ObligationKind, list]:
    out: dict[ObligationKind, list] = {}
    for o in PatternExtractor().extract(parse_clauses(text)):
        out.setdefault(o.kind, []).append(o)
    return out


def one(text: str, kind: ObligationKind):
    found = kinds(text).get(kind)
    assert found, f"no {kind.value} extracted from:\n{text}"
    return found[0]


class TestParseDate:
    @pytest.mark.parametrize("raw,expected", [
        ("2026-03-31", dt.date(2026, 3, 31)),
        ("31 March 2026", dt.date(2026, 3, 31)),
        ("31st March, 2026", dt.date(2026, 3, 31)),
        ("March 31, 2026", dt.date(2026, 3, 31)),
        ("1 Jan 2027", dt.date(2027, 1, 1)),
    ])
    def test_formats_contracts_actually_use(self, raw, expected):
        assert parse_date(raw) == expected

    @pytest.mark.parametrize("raw", ["not a date", "", "4% of the base charge", "31 Smarch 2026"])
    def test_rejects_non_dates(self, raw):
        assert parse_date(raw) is None

    def test_rejects_impossible_date(self):
        assert parse_date("31 February 2026") is None


class TestParseNumber:
    def test_prefers_parenthetical_digits(self):
        # Contracts write "ninety (90) days"; the digits are the reliable part.
        assert parse_number("ninety (90) days") == Decimal("90")

    def test_strips_thousands_separators(self):
        assert parse_number("10,000 units") == Decimal("10000")

    def test_returns_none_when_no_number(self):
        assert parse_number("written notice") is None


class TestClauseSegmentation:
    TEXT = """Preamble text here.

## 4.2 Rate Card
Body of 4.2.

## 12.3 Term
Body of 12.3.
"""

    def test_splits_on_numbered_headings(self):
        assert [c.section for c in parse_clauses(self.TEXT)] == ["0", "4.2", "12.3"]

    def test_preamble_is_never_dropped(self):
        pre = parse_clauses(self.TEXT)[0]
        assert pre.section == "0"
        assert "Preamble text" in pre.text

    def test_citation_is_human_readable(self):
        c = parse_clauses(self.TEXT)[1]
        assert c.citation() == "§4.2 Rate Card"

    def test_data_lines_are_not_mistaken_for_headings(self):
        # "1,100 per tonne" must stay in the body, not become clause 1.
        text = "## 4.2 Rates\n- Dry van (DVL-01): USD 1,100 per tonne\n"
        assert [c.section for c in parse_clauses(text)] == ["4.2"]


class TestRateCards:
    def test_prose_cap(self):
        o = one("## 4.2 Rates\nExpedited handling shall not exceed USD 240 per shipment.",
                ObligationKind.RATE_CAP)
        assert o.params["max_unit_price"] == "240"
        assert o.params["uom"] == "shipment"
        assert o.params["description_match"] == "Expedited handling"

    def test_item_name_does_not_absorb_the_heading(self):
        o = one("## 4.2 Rate Card\nExpedited handling shall not exceed USD 240 per shipment.",
                ObligationKind.RATE_CAP)
        assert "Rate Card" not in o.params["description_match"]

    def test_item_name_does_not_run_backwards_across_lines(self):
        text = ("## 4.2 Rate Card\n"
                "- Dry van linehaul (DVL-01): USD 1,100 per tonne\n"
                "Expedited handling shall not exceed USD 240 per shipment.\n")
        names = {o.params["description_match"] for o in kinds(text)[ObligationKind.RATE_CAP]}
        assert "Expedited handling" in names
        assert not any("tonne" in n for n in names)

    def test_bulleted_rate_card(self):
        text = ("## 4.2 Rate Card\n"
                "- Dry van linehaul (DVL-01): USD 1,100 per tonne\n"
                "- Reefer linehaul (RFL-02): USD 1,420 per tonne\n")
        caps = {o.params.get("sku"): o.params["max_unit_price"]
                for o in kinds(text)[ObligationKind.RATE_CAP]}
        assert caps == {"DVL-01": "1100", "RFL-02": "1420"}

    def test_pipe_table_rate_card(self):
        text = ("## 8.1 Accessorials\n\n"
                "| Service | Code | Rate | Unit |\n"
                "|---|---|---|---|\n"
                "| Residential delivery | RESI | 45.00 | per stop |\n"
                "| Liftgate service | LFTG | 75.00 | per shipment |\n")
        caps = {o.params.get("sku"): (o.params["max_unit_price"], o.params.get("uom"))
                for o in kinds(text)[ObligationKind.RATE_CAP]}
        assert caps == {"RESI": ("45.00", "stop"), "LFTG": ("75.00", "shipment")}

    def test_a_rate_also_fixes_the_billing_basis(self):
        text = "## 4.2 Rates\n- Dry van linehaul (DVL-01): USD 1,100 per tonne\n"
        basis = kinds(text)[ObligationKind.UOM_BASIS]
        assert basis[0].params["uom"] == "tonne"
        assert basis[0].params["sku"] == "DVL-01"

    def test_a_rate_with_no_item_selector_yields_no_billing_basis(self):
        # A basis obligation that matches every line on every invoice would
        # flag the whole ledger, so the guard drops it.
        from clauseledger.extract import _basis_from_rate

        assert list(_basis_from_rate({"uom": "tonne"}, "quote")) == []
        assert list(_basis_from_rate({"max_unit_price": "10"}, "quote")) == []
        assert list(_basis_from_rate({"uom": "tonne", "sku": "X-1"}, "quote"))


class TestEscalators:
    def test_word_and_digit_percentage(self):
        o = one("## 4.5 Adjustment\nAny increase shall not exceed five percent (5%).",
                ObligationKind.ESCALATOR_CAP)
        assert o.params["max_pct"] == "5"

    def test_survives_a_cross_reference(self):
        # "clause 4.2" contains a dot, which must not end the match.
        o = one("## 4.5 Adjustment\nAny annual increase to the rates in clause 4.2 "
                "shall not exceed five percent (5%) and shall be linked to CPI.",
                ObligationKind.ESCALATOR_CAP)
        assert o.params["max_pct"] == "5"
        assert o.params["index"] == "CPI"
        assert o.params["period"] == "annual"


class TestSurcharges:
    def test_percentage_cap_and_expiry(self):
        o = one("## 7.1 Fuel\nA fuel surcharge of up to 4% of the Base Freight Charge "
                "may be applied. This surcharge expires on 31 March 2026.",
                ObligationKind.SURCHARGE_ALLOWED)
        assert o.params["max_pct_of_base"] == "4"
        assert o.params["code"] == "FUEL"
        assert o.valid_to == dt.date(2026, 3, 31)

    def test_expiry_is_found_past_an_earlier_up_to(self):
        # "up to 4%" introduces a percentage, not a date; the real expiry is later.
        o = one("## 7.1 Fuel\nA fuel surcharge of up to 4% applies until 30 June 2026.",
                ObligationKind.SURCHARGE_ALLOWED)
        assert o.valid_to == dt.date(2026, 6, 30)

    def test_flat_cap_and_both_window_ends(self):
        o = one("## 7.2 Peak\nA peak surcharge of up to USD 300 per shipment applies "
                "with effect from 1 November 2026 until 15 January 2027.",
                ObligationKind.SURCHARGE_ALLOWED)
        assert o.params["max_amount"] == "300"
        assert o.valid_from == dt.date(2026, 11, 1)
        assert o.valid_to == dt.date(2027, 1, 15)


class TestRebatesAndCommitments:
    def test_rebate_threshold_and_scope(self):
        o = one("## 5.4 Rebate\nThe Customer shall receive a rebate of three percent "
                "(3%) on linehaul volumes exceeding 250 tonnes.",
                ObligationKind.VOLUME_REBATE)
        assert o.params["rebate_pct"] == "3"
        assert o.params["threshold_qty"] == "250"
        # Scope matters: an unscoped rebate accrues against unrelated accessorials.
        assert o.params["description_match"] == "linehaul"

    def test_spend_threshold_is_not_a_quantity(self):
        o = one("## 5.5 Rebate\nA rebate of 2% applies on purchases exceeding "
                "USD 100,000.", ObligationKind.VOLUME_REBATE)
        assert o.params.get("threshold_amount") == "100000"
        assert "threshold_qty" not in o.params

    def test_minimum_commitment(self):
        o = one("## 9.3 Minimum Volume Commitment\nThe Customer agrees to a minimum "
                "annual spend of USD 650,000.", ObligationKind.MIN_COMMITMENT)
        assert o.params["amount"] == "650000"
        assert o.params["period"] == "annual"


class TestServiceLevels:
    def test_target_and_credit_across_sentences(self):
        # Drafting splits the target and the remedy; a sentence-bounded pattern
        # would find neither.
        o = one("## 6.1 Service Levels\nThe Carrier shall maintain on-time delivery of "
                "at least 97%, measured monthly. Where the monthly figure falls below "
                "that threshold, the Customer is entitled to a credit of 5% of the "
                "charges for the affected month.", ObligationKind.SLA_CREDIT)
        assert o.params == {"metric": "on_time_pct", "threshold": "97", "credit_pct": "5"}

    def test_uptime_is_normalised(self):
        o = one("## 6.2 Uptime\nVendor shall maintain uptime of at least 99.5%; a breach "
                "entitles the Customer to a credit of 10% of monthly fees.",
                ObligationKind.SLA_CREDIT)
        assert o.params["metric"] == "uptime_pct"


class TestPaymentAndNotice:
    def test_discount_terms(self):
        o = one("## 9.2 Payment\nA 2% discount applies if payment is settled within "
                "10 days.", ObligationKind.PAYMENT_DISCOUNT)
        assert (o.params["pct"], o.params["within_days"]) == ("2", "10")

    def test_shorthand_terms(self):
        o = one("## 9.2 Payment\nTerms are 2/10 net 30.", ObligationKind.PAYMENT_DISCOUNT)
        assert o.params["pct"] == "2"
        assert o.params["within_days"] == "10"
        assert o.params["net_days"] == "30"

    def test_renewal_notice_is_tagged_as_such(self):
        o = one("## 12.3 Term\nThis Agreement shall automatically renew unless either "
                "party gives not less than ninety (90) days' written notice prior to the "
                "end of the then-current term.", ObligationKind.NOTICE_PERIOD)
        assert o.params == {"days": "90", "purpose": "renewal"}

    def test_rate_change_notice_is_not_a_renewal_notice(self):
        # Conflating the two turns every price-review clause into a fake
        # auto-renewal alarm.
        o = one("## 4.5 Adjustment\nNo rate adjustment shall take effect without thirty "
                "(30) days' prior written notice.", ObligationKind.NOTICE_PERIOD)
        assert o.params["purpose"] == "price_change"


class TestTax:
    def test_rate(self):
        o = one("## 11.2 Taxes\nApplicable sales tax shall be charged at 8.5% on all "
                "taxable freight services.", ObligationKind.TAX_RATE)
        assert o.params["expected_pct"] == "8.5"

    def test_gst(self):
        o = one("## 11.2 Taxes\nGST shall be charged at 18% on all services.",
                ObligationKind.TAX_RATE)
        assert o.params["expected_pct"] == "18"


class TestPriceFreeze:
    def test_hold_period(self):
        o = one("## 4.8 Price Hold\nRates shall remain firm until 30 June 2026.",
                ObligationKind.PRICE_FREEZE)
        assert o.valid_to == dt.date(2026, 6, 30)


class TestExtractorRestraint:
    """The extractor must under-claim rather than invent terms."""

    @pytest.mark.parametrize("text", [
        "## 1.1 Definitions\n\"Business Day\" means a day other than a Saturday.",
        "## 15.1 Governing Law\nThis Agreement is governed by the laws of Delaware.",
        "## 3.1 Scope\nThe Carrier shall provide road freight services.",
        "",
    ])
    def test_prose_without_a_checkable_term_yields_nothing(self, text):
        assert PatternExtractor().extract(parse_clauses(text)) == []

    def test_every_obligation_carries_its_source_quote(self):
        text = ("## 4.2 Rates\nExpedited handling shall not exceed USD 240 per shipment.\n"
                "## 12.3 Term\nEither party may give ninety (90) days' notice to terminate.")
        obs = PatternExtractor().extract(parse_clauses(text))
        assert obs
        for o in obs:
            assert o.source_quote.strip(), f"{o.kind} has no quote to cite"
            assert o.clause_section


class TestBuildContract:
    TEXT = ("This Agreement is effective from 1 January 2026 and expires on "
            "31 December 2026.\n\n"
            "## 12.3 Term\nThis Agreement shall automatically renew unless either party "
            "gives ninety (90) days' written notice.\n")

    def test_reads_the_term_from_the_text(self):
        c = build_contract(self.TEXT, contract_id="C", counterparty="V")
        assert c.effective_from == dt.date(2026, 1, 1)
        assert c.effective_to == dt.date(2026, 12, 31)

    def test_detects_auto_renewal(self):
        assert build_contract(self.TEXT, contract_id="C", counterparty="V").auto_renews

    def test_explicit_dates_win_over_the_text(self):
        c = build_contract(self.TEXT, contract_id="C", counterparty="V",
                           effective_to=dt.date(2027, 3, 31))
        assert c.effective_to == dt.date(2027, 3, 31)


class TestTermSheet:
    def test_hand_authored_obligations_are_used_verbatim(self):
        sheet = TermSheet.from_json(json.dumps({"obligations": [
            {"kind": "rate_cap", "clause_section": "4.2",
             "params": {"max_unit_price": "999", "sku": "X-1"}}
        ]}))
        c = build_contract("## 4.2 Rates\nNothing parseable here.",
                           contract_id="C", counterparty="V", extractor=sheet)
        assert len(c.obligations) == 1
        assert c.obligations[0].params["max_unit_price"] == "999"

    def test_accepts_a_bare_list(self):
        sheet = TermSheet.from_json(json.dumps([
            {"kind": "notice_period", "clause_section": "12.3", "params": {"days": "60"}}
        ]))
        assert sheet.extract([])[0].params["days"] == "60"


class TestLLMExtractor:
    """The model seam, driven by a fake so no network is involved."""

    CLAUSE = "## 4.2 Rates\nSomething only a model could read."

    def test_parses_a_well_formed_response(self):
        def fake(_prompt: str) -> str:
            return json.dumps([{
                "kind": "rate_cap",
                "params": {"max_unit_price": "1100", "sku": "DVL-01"},
                "source_quote": "rates shall not exceed",
                "confidence": 0.9,
            }])
        obs = LLMExtractor(fake).extract(parse_clauses(self.CLAUSE))
        assert len(obs) == 1
        assert obs[0].params["max_unit_price"] == "1100"

    def test_strips_markdown_fences(self):
        def fake(_p: str) -> str:
            return '```json\n[{"kind":"notice_period","params":{"days":"90"}}]\n```'
        assert LLMExtractor(fake).extract(parse_clauses(self.CLAUSE))[0].params["days"] == "90"

    def test_confidence_is_capped_below_certainty(self):
        # A model reading a contract is evidence, not proof.
        def fake(_p: str) -> str:
            return json.dumps([{"kind": "rate_cap", "params": {"max_unit_price": "1"},
                                "confidence": 1.0}])
        o = LLMExtractor(fake).extract(parse_clauses(self.CLAUSE))[0]
        assert o.confidence <= LLMExtractor.MAX_CONFIDENCE

    @pytest.mark.parametrize("response", [
        "not json at all",
        '{"kind": "rate_cap"}',            # object, not a list
        '[{"kind": "not_a_real_kind"}]',   # unknown kind
        '[{"kind": "rate_cap"}]',          # no params
        '["just a string"]',
        "",
    ])
    def test_bad_responses_are_dropped_not_guessed(self, response):
        assert LLMExtractor(lambda _p: response).extract(parse_clauses(self.CLAUSE)) == []

    def test_a_raising_model_does_not_break_extraction(self):
        def boom(_p: str) -> str:
            raise RuntimeError("API down")
        assert LLMExtractor(boom).extract(parse_clauses(self.CLAUSE)) == []


class TestSegmentationRobustness:
    """Regression tests for lines that only look like headings."""

    def test_a_wrapped_date_is_not_a_section_heading(self):
        # "...ending on\n20 December 2026." reads as a section 20 titled
        # "December 2026", which cuts the sentence in half and takes the term's
        # end date with it.
        text = ("## 1.1 Period\n"
                "This engagement covers the period commencing on 1 January 2026 "
                "and ending on\n20 December 2026.\n")
        sections = [c.section for c in parse_clauses(text)]
        assert sections == ["1.1"]
        assert "20 December 2026" in parse_clauses(text)[0].text

    def test_a_blank_line_lets_the_next_heading_through(self):
        # The line before a heading often does not end in a full stop.
        text = ("## 1.1 Order\n"
                "Initial Term: 1 February 2026 to 31 January 2027\n\n"
                "## 4.2 Rates\nWidget shall not exceed USD 10 per unit.\n")
        assert [c.section for c in parse_clauses(text)] == ["1.1", "4.2"]

    def test_a_markdown_heading_is_always_a_heading(self):
        text = ("## 1.1 Order\n"
                "Initial Term: 1 February 2026 to 31 January 2027\n"
                "## 4.2 Rates\nWidget shall not exceed USD 10 per unit.\n")
        assert [c.section for c in parse_clauses(text)] == ["1.1", "4.2"]

    def test_a_lowercase_continuation_after_a_number_is_not_a_heading(self):
        text = "## 3.1 Scope\nThe Carrier shall deliver\n20 pallets per week.\n"
        assert [c.section for c in parse_clauses(text)] == ["3.1"]

    def test_a_rate_still_parses_after_the_stricter_rules(self):
        text = ("## 4.2 Rate Card\n\n"
                "- Dry van linehaul (DVL-01): USD 1,100 per tonne\n")
        o = one(text, ObligationKind.RATE_CAP)
        assert o.params["max_unit_price"] == "1100"
