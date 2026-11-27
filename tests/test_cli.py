"""The command line, including its exit codes.

The non-zero exit on new leakage is the feature that makes this runnable on a
schedule rather than remembered once a year, so it is tested as carefully as
the rules.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clauseledger.cli import main

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = ROOT / "samples" / "contracts" / "northwind_logistics.md"
INVOICES = ROOT / "samples" / "invoices"

pytestmark = pytest.mark.skipif(not CONTRACT.exists(), reason="sample data absent")

BASE = ["--contract", str(CONTRACT), "--counterparty", "Northwind Logistics Inc.",
        "--invoices", str(INVOICES), "--today", "2026-11-27"]


class TestDemo:
    def test_runs_and_reports(self, capsys):
        assert main(["demo"]) == 0
        out = capsys.readouterr().out
        assert "Northwind Logistics Inc." in out
        assert "Recoverable" in out

    @pytest.mark.parametrize("fmt", ["console", "markdown", "html", "json"])
    def test_every_format_renders(self, capsys, fmt):
        assert main(["demo", "--format", fmt]) == 0
        assert capsys.readouterr().out.strip()

    def test_json_output_parses(self, capsys):
        main(["demo", "--format", "json"])
        data = json.loads(capsys.readouterr().out)
        assert data["totals"]["recoverable"] == "59587.25"


class TestAudit:
    def test_audits_a_directory_of_invoices(self, capsys):
        assert main(["audit", *BASE]) == 0
        assert "59,587.25" in capsys.readouterr().out

    def test_writes_to_a_file(self, tmp_path, capsys):
        out = tmp_path / "pack.html"
        assert main(["audit", *BASE, "--format", "html", "--out", str(out)]) == 0
        assert out.read_text().startswith("<!doctype html>")
        assert "recoverable" in capsys.readouterr().err

    def test_accepts_explicit_globs(self, capsys):
        argv = ["audit", "--contract", str(CONTRACT), "--today", "2026-11-27",
                "--invoices", str(INVOICES / "INV-2026-0214.json")]
        assert main(argv) == 0
        assert "15,000.00" in capsys.readouterr().out

    def test_fixing_today_makes_output_reproducible(self, capsys):
        main(["audit", *BASE, "--format", "json"])
        first = capsys.readouterr().out
        main(["audit", *BASE, "--format", "json"])
        second = capsys.readouterr().out
        strip = lambda t: "\n".join(
            l for l in t.splitlines() if "generated_at" not in l
        )
        assert strip(first) == strip(second)


class TestFailOver:
    def test_exits_two_when_leakage_exceeds_the_threshold(self, capsys):
        assert main(["audit", *BASE, "--fail-over", "1000"]) == 2
        assert "FAIL" in capsys.readouterr().err

    def test_exits_zero_when_under_the_threshold(self, capsys):
        assert main(["audit", *BASE, "--fail-over", "100000"]) == 0

    def test_rejects_a_non_numeric_threshold(self):
        with pytest.raises(SystemExit):
            main(["audit", *BASE, "--fail-over", "lots"])


class TestTermsAndClauses:
    def test_terms_lists_what_will_be_checked(self, capsys):
        assert main(["terms", "--contract", str(CONTRACT)]) == 0
        out = capsys.readouterr().out
        assert "rate_cap" in out
        assert "notice_period" in out

    def test_terms_as_json(self, capsys):
        assert main(["terms", "--contract", str(CONTRACT), "--format", "json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert any(o["kind"] == "volume_rebate" for o in data)

    def test_clauses_shows_the_segmentation(self, capsys):
        assert main(["clauses", "--contract", str(CONTRACT)]) == 0
        out = capsys.readouterr().out
        assert "§4.2" in out and "§12.3" in out

    def test_a_term_sheet_replaces_extraction(self, tmp_path, capsys):
        sheet = tmp_path / "terms.json"
        sheet.write_text(json.dumps([{
            "kind": "rate_cap", "clause_section": "4.2",
            "params": {"sku": "DVL-01", "max_unit_price": "1000"},
        }]))
        argv = ["terms", "--contract", str(CONTRACT), "--terms", str(sheet),
                "--format", "json"]
        assert main(argv) == 0
        data = json.loads(capsys.readouterr().out)
        assert len(data) == 1
        assert data[0]["params"]["max_unit_price"] == "1000"


class TestErrorHandling:
    def test_a_missing_contract_fails_clearly(self):
        with pytest.raises(SystemExit, match="contract not found"):
            main(["audit", "--contract", "/nope.md", "--invoices", str(INVOICES)])

    def test_no_matching_invoices_fails_clearly(self):
        with pytest.raises(SystemExit, match="no invoice files matched"):
            main(["audit", "--contract", str(CONTRACT), "--invoices", "/nope/*.json"])

    def test_malformed_invoice_json_names_the_file(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        with pytest.raises(SystemExit, match="bad.json"):
            main(["audit", "--contract", str(CONTRACT), "--invoices", str(bad)])

    def test_an_invoice_missing_required_fields_names_the_file(self, tmp_path):
        bad = tmp_path / "incomplete.json"
        bad.write_text(json.dumps({"id": "x"}))
        with pytest.raises(SystemExit, match="not a valid invoice"):
            main(["audit", "--contract", str(CONTRACT), "--invoices", str(bad)])

    def test_a_bad_date_is_rejected_with_the_expected_format(self):
        with pytest.raises(SystemExit, match="YYYY-MM-DD"):
            main(["audit", "--contract", str(CONTRACT), "--invoices", str(INVOICES),
                  "--today", "27/11/2026"])
