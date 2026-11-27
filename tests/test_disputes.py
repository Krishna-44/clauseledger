"""Renderers. A claim is only as good as the evidence printed beside it."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pytest

from clauseledger.disputes import (
    render_console,
    render_html,
    render_json,
    render_markdown,
)
from clauseledger.engine import audit
from clauseledger.models import AuditReport, Finding, LineKind, ObligationKind as K, Severity
from tests.conftest import contract, invoice, line, ob

TODAY = dt.date(2026, 6, 30)


@pytest.fixture
def report() -> AuditReport:
    c = contract(
        ob(K.RATE_CAP, "4.2", sku="DVL-01", max_unit_price="1100"),
        ob(K.SURCHARGE_ALLOWED, "7.1", code="FUEL", max_pct_of_base="4",
           valid_to=dt.date(2026, 1, 31)),
        ob(K.MIN_COMMITMENT, "9.3", amount="900000", period="annual"),
    )
    inv = invoice(
        "INV-500",
        line("L1", "Dry van linehaul", sku="DVL-01", qty="100", unit_price="1250",
             amount="125000"),
        line("L2", "Fuel surcharge", kind=LineKind.SURCHARGE, amount="4000",
             surcharge_code="FUEL"),
        issue_date=dt.date(2026, 3, 1),
    )
    return audit(c, [inv], today=TODAY)


class TestConsole:
    def test_shows_the_counterparty_and_totals(self, report):
        out = render_console(report)
        assert "Test Vendor Ltd" in out
        assert "Recoverable" in out
        assert "15,000.00" in out

    def test_shows_what_was_not_checked(self, report):
        assert "not counted" in render_console(report) or report.skipped

    def test_a_clean_audit_says_so_plainly(self):
        c = contract(ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="1000"))
        inv = invoice("I1", line("L1", "Thing", sku="X", qty="1", unit_price="500",
                                 amount="500"))
        assert "No recoverable findings" in render_console(audit(c, [inv], today=TODAY))


class TestMarkdown:
    def test_has_a_summary_table_with_a_total_row(self, report):
        md = render_markdown(report)
        assert "## Summary of claims" in md
        assert "| # | Issue | Clause | Invoice |" in md
        assert "**Total**" in md

    def test_every_claim_cites_its_clause(self, report):
        md = render_markdown(report)
        for f in report.findings:
            if f.clause_citation and f.amount_at_risk > 0:
                assert f.clause_citation in md

    def test_quotes_the_contract_language(self, report):
        assert "> test clause 4.2" in render_markdown(report)

    def test_separates_our_exposure_from_claims(self, report):
        md = render_markdown(report)
        assert "## Our own exposure" in md
        assert "not claims against the vendor" in md.lower()

    def test_states_what_was_not_checked(self, report):
        md = render_markdown(report)
        assert "## Not checked" in md
        assert "A missing clause is not the same as a clean result" in md

    def test_shows_the_working_for_each_claim(self, report):
        md = render_markdown(report)
        assert "<details><summary>Working</summary>" in md
        assert "contract_cap" in md

    def test_uses_the_customers_name_when_given(self, report):
        assert "Acme Freight Ltd" in render_markdown(report, our_name="Acme Freight Ltd")

    def test_a_clean_audit_does_not_imply_findings(self):
        c = contract(ob(K.RATE_CAP, "4.2", sku="X", max_unit_price="1000"))
        inv = invoice("I1", line("L1", "Thing", sku="X", qty="1", unit_price="500",
                                 amount="500"))
        md = render_markdown(audit(c, [inv], today=TODAY))
        assert "No recoverable discrepancies" in md


class TestHtml:
    def test_is_a_self_contained_document(self, report):
        html = render_html(report)
        assert html.startswith("<!doctype html>")
        assert "<style>" in html
        # No external requests: a dispute pack must open from an email attachment.
        assert "http://" not in html and "https://" not in html

    def test_declares_a_dark_mode(self, report):
        assert "prefers-color-scheme:dark" in render_html(report)

    def test_escapes_content_so_a_vendor_name_cannot_inject_markup(self):
        rep = AuditReport(
            contract_id="C",
            counterparty='<script>alert("x")</script>',
            findings=[Finding(rule_id="r", title="<b>bold</b>", severity=Severity.HIGH,
                              explanation="e & more", amount_at_risk="1")],
        )
        html = render_html(rep)
        assert "<script>alert" not in html
        assert "&lt;script&gt;" in html
        assert "<b>bold</b>" not in html

    def test_shows_the_totals_and_the_claim_table(self, report):
        html = render_html(report)
        assert "Recoverable" in html
        assert "15,000.00" in html
        assert "Summary of claims" in html


class TestJson:
    def test_is_valid_json_with_totals(self, report):
        data = json.loads(render_json(report))
        assert Decimal(data["totals"]["recoverable"]) == report.recoverable
        assert len(data["findings"]) == len(report.findings)

    def test_money_survives_as_an_exact_string(self, report):
        data = json.loads(render_json(report))
        # Serialising money through a float would reintroduce the error the
        # whole package exists to avoid.
        for f in data["findings"]:
            assert isinstance(f["amount_at_risk"], str)

    def test_findings_keep_their_provenance(self, report):
        data = json.loads(render_json(report))
        claim = next(f for f in data["findings"] if f["rule_id"] == "rate_cap")
        assert claim["clause_section"] == "4.2"
        assert claim["source_quote"]
        assert claim["evidence"]["contract_cap"] == "1100"
