"""The HTTP surface. Stateless: documents arrive, a report leaves, nothing is kept."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clauseledger.api import app

ROOT = Path(__file__).resolve().parent.parent
HAS_SAMPLES = (ROOT / "samples" / "contracts" / "northwind_logistics.md").exists()


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture(scope="module")
def sample_body(client):
    if not HAS_SAMPLES:
        pytest.skip("sample data absent")
    d = client.get("/api/demo/inputs").json()
    return {"contract": d["contract"], "invoices": d["invoices"], "today": d["today"]}


class TestMeta:
    def test_health(self, client):
        assert client.get("/api/health").json()["status"] == "ok"

    def test_the_ui_is_served(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "ClauseLedger" in r.text

    def test_rules_are_self_describing(self, client):
        d = client.get("/api/rules").json()
        assert d["count"] >= 14
        ids = {r["id"] for r in d["rules"]}
        assert {"rate_cap", "surcharge", "volume_rebate", "notice_period"} <= ids
        for r in d["rules"]:
            assert r["doc"], f"{r['id']} has no description"

    def test_openapi_is_generated(self, client):
        assert client.get("/openapi.json").status_code == 200


@pytest.mark.skipif(not HAS_SAMPLES, reason="sample data absent")
class TestDemoEndpoints:
    def test_demo_runs_with_one_get(self, client):
        d = client.get("/api/demo").json()
        assert d["totals"]["recoverable"] == "59587.25"
        assert "Synthetic" in d["note"]

    def test_demo_inputs_prefill_the_ui(self, client):
        d = client.get("/api/demo/inputs").json()
        assert len(d["invoices"]) == 6
        assert "MASTER SERVICES AGREEMENT" in d["contract"]["text"]


@pytest.mark.skipif(not HAS_SAMPLES, reason="sample data absent")
class TestAudit:
    def test_audit_returns_findings_and_totals(self, client, sample_body):
        d = client.post("/api/audit", json=sample_body).json()
        assert d["totals"]["recoverable"] == "59587.25"
        assert d["invoices_examined"] == 6
        assert len(d["findings"]) > 10

    def test_money_is_serialised_as_exact_strings(self, client, sample_body):
        d = client.post("/api/audit", json=sample_body).json()
        for f in d["findings"]:
            assert isinstance(f["amount_at_risk"], str)

    def test_html_pack(self, client, sample_body):
        r = client.post("/api/audit/html", json=sample_body)
        assert r.text.startswith("<!doctype html>")
        assert "Summary of claims" in r.text

    def test_markdown_pack(self, client, sample_body):
        r = client.post("/api/audit/markdown", json=sample_body)
        assert "# Billing review" in r.text

    def test_today_is_honoured(self, client, sample_body):
        # Claims against the vendor do not move with the calendar — an overcharge
        # is an overcharge whenever it is noticed. Our own exposure does: early in
        # the term the spend commitment is on pace and no notice deadline is near.
        early = dict(sample_body, today="2026-02-01")
        late = client.post("/api/audit", json=sample_body).json()
        soon = client.post("/api/audit", json=early).json()
        assert late["totals"]["recoverable"] == soon["totals"]["recoverable"]
        assert late["totals"]["exposure"] != soon["totals"]["exposure"]
        assert soon["totals"]["exposure"] == "0.00"

    def test_terms_endpoint_shows_what_would_be_checked(self, client, sample_body):
        d = client.post("/api/terms", json={"contract": sample_body["contract"]}).json()
        assert len(d["obligations"]) > 15
        assert d["auto_renews"] is True

    def test_clauses_endpoint_shows_segmentation(self, client, sample_body):
        d = client.post("/api/clauses", json={"contract": sample_body["contract"]}).json()
        assert d["count"] >= 10

    def test_portfolio_rolls_several_contracts_up(self, client, sample_body):
        d = client.post("/api/portfolio", json=[sample_body, sample_body]).json()
        assert d["summary"]["contracts"] == 2
        assert d["summary"]["invoices"] == 12
        assert "rate_cap" in d["summary"]["by_rule"]


class TestValidation:
    def test_an_empty_contract_is_rejected_with_a_reason(self, client):
        r = client.post("/api/audit", json={"contract": {"text": ""}, "invoices": []})
        assert r.status_code == 422
        assert "empty" in r.json()["detail"]

    def test_a_contract_with_no_invoices_still_audits(self, client):
        body = {"contract": {"text": "## 12.3 Term\nNinety (90) days' notice to "
                                     "terminate before the end of the term."},
                "invoices": []}
        r = client.post("/api/audit", json=body)
        assert r.status_code == 200
        # Silence here must be reported as unchecked, not as clean.
        assert r.json()["skipped"]

    def test_a_malformed_invoice_is_a_422_not_a_500(self, client):
        body = {"contract": {"text": "## 4.2 Rates\nX shall not exceed USD 1 per unit."},
                "invoices": [{"id": "x"}]}
        assert client.post("/api/audit", json=body).status_code == 422

    def test_a_term_sheet_can_be_supplied_instead_of_text(self, client):
        body = {
            "contract": {
                "text": "## 4.2 Rates\nNothing a pattern can read.",
                "currency": "USD",
                "term_sheet": [{"kind": "rate_cap", "clause_section": "4.2",
                                "params": {"sku": "X", "max_unit_price": "100"}}],
            },
            "invoices": [{
                "id": "i1", "vendor": "V", "number": "N1", "issue_date": "2026-03-01",
                "lines": [{"id": "L1", "description": "Thing", "sku": "X", "qty": "10",
                           "unit_price": "150", "amount": "1500"}],
            }],
        }
        d = client.post("/api/audit", json=body).json()
        assert d["totals"]["recoverable"] == "500.00"

    def test_an_empty_portfolio_is_rejected(self, client):
        assert client.post("/api/portfolio", json=[]).status_code == 422


class TestStatelessness:
    def test_nothing_leaks_between_requests(self, client):
        """A second audit must not see the first request's documents."""
        body = {
            "contract": {"text": "## 4.2 Rates\nThing shall not exceed USD 100 per unit.",
                         "contract_id": "first"},
            "invoices": [{
                "id": "i1", "vendor": "V", "number": "N1", "issue_date": "2026-03-01",
                "lines": [{"id": "L1", "description": "Thing", "qty": "1",
                           "unit_price": "500", "amount": "500"}],
            }],
        }
        first = client.post("/api/audit", json=body).json()
        assert first["invoices_examined"] == 1

        second = client.post("/api/audit", json={
            "contract": {"text": "## 4.2 Rates\nThing shall not exceed USD 100 per unit.",
                         "contract_id": "second"},
            "invoices": [],
        }).json()
        assert second["invoices_examined"] == 0
        assert second["findings"] == []
