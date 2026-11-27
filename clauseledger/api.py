"""JSON API and a small web UI.

Stateless by design. The service holds no contracts and no invoices: documents
arrive in the request, the audit runs in memory, and the report goes back. For
a tool whose whole job is reading commercially sensitive paper, not storing it
is a feature, and it makes the service trivial to run inside a company's own
network.
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import __version__
from .disputes import render_html, render_markdown
from .engine import audit, portfolio_summary
from .extract import PatternExtractor, TermSheet, build_contract, parse_clauses
from .models import AuditReport, Invoice

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
SAMPLES = HERE.parent / "samples"

app = FastAPI(
    title="ClauseLedger",
    version=__version__,
    description=(
        "Audit invoices against the contract that governs them. "
        "Nothing is stored: documents are read from the request and discarded."
    ),
)


# --------------------------------------------------------------------------- #
# request models
# --------------------------------------------------------------------------- #

class ContractInput(BaseModel):
    text: str = Field(description="Contract text, ideally with numbered clauses")
    contract_id: str = "contract-1"
    counterparty: str = "Counterparty"
    title: str = ""
    currency: str = "USD"
    effective_from: _dt.date | None = None
    effective_to: _dt.date | None = None
    auto_renews: bool = False
    #: Hand-authored obligations, used instead of extracting from the text.
    term_sheet: list[dict[str, Any]] | None = None


class AuditRequest(BaseModel):
    contract: ContractInput
    invoices: list[Invoice] = Field(default_factory=list)
    today: _dt.date | None = Field(
        default=None, description="Fixes 'now' so results are reproducible"
    )


class TermsRequest(BaseModel):
    contract: ContractInput


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _contract_from(payload: ContractInput):
    if not payload.text.strip() and not payload.term_sheet:
        raise HTTPException(422, "contract text is empty and no term sheet was supplied")
    extractor = (
        TermSheet(payload.term_sheet) if payload.term_sheet else PatternExtractor()
    )
    try:
        return build_contract(
            payload.text,
            contract_id=payload.contract_id,
            counterparty=payload.counterparty,
            title=payload.title,
            currency=payload.currency,
            effective_from=payload.effective_from,
            effective_to=payload.effective_to,
            auto_renews=payload.auto_renews,
            extractor=extractor,
        )
    except Exception as exc:
        raise HTTPException(422, f"could not read the contract: {exc}") from exc


def _report_payload(report: AuditReport) -> dict:
    data = json.loads(report.model_dump_json())
    data["totals"] = {
        "recoverable": str(report.recoverable),
        "weighted_recoverable": str(report.weighted_recoverable),
        "exposure": str(report.exposure),
        "findings": len(report.findings),
    }
    return data


def _demo_inputs() -> tuple[str, list[Invoice]]:
    contract_path = SAMPLES / "contracts" / "northwind_logistics.md"
    inv_dir = SAMPLES / "invoices"
    if not contract_path.exists():
        raise HTTPException(503, "sample data is not bundled in this install")
    invoices = [
        Invoice(**json.loads(p.read_text())) for p in sorted(inv_dir.glob("*.json"))
    ]
    return contract_path.read_text(), invoices


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> str:
    page = WEB / "index.html"
    if not page.exists():
        return "<h1>ClauseLedger</h1><p>API is running. See <a href='/docs'>/docs</a>.</p>"
    return page.read_text()


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "version": __version__, "stateless": True}


@app.post("/api/terms")
def extract_terms(req: TermsRequest) -> dict:
    """Show what would be checked, before running an audit."""
    contract = _contract_from(req.contract)
    return {
        "counterparty": contract.counterparty,
        "effective_from": contract.effective_from,
        "effective_to": contract.effective_to,
        "auto_renews": contract.auto_renews,
        "clauses": [json.loads(c.model_dump_json()) for c in contract.clauses],
        "obligations": [json.loads(o.model_dump_json()) for o in contract.obligations],
    }


@app.post("/api/clauses")
def segment(req: TermsRequest) -> dict:
    """How the contract was split up. The first thing to check when a clause
    was not picked up."""
    clauses = parse_clauses(req.contract.text)
    return {"count": len(clauses),
            "clauses": [json.loads(c.model_dump_json()) for c in clauses]}


@app.post("/api/audit")
def run_audit(req: AuditRequest) -> dict:
    contract = _contract_from(req.contract)
    report = audit(contract, req.invoices, today=req.today)
    return _report_payload(report)


@app.post("/api/audit/html", response_class=HTMLResponse)
def run_audit_html(req: AuditRequest) -> str:
    contract = _contract_from(req.contract)
    report = audit(contract, req.invoices, today=req.today)
    return render_html(report)


@app.post("/api/audit/markdown", response_class=PlainTextResponse)
def run_audit_markdown(req: AuditRequest) -> str:
    contract = _contract_from(req.contract)
    report = audit(contract, req.invoices, today=req.today)
    return render_markdown(report)


@app.get("/api/demo")
def demo() -> dict:
    """The bundled sample audit, so the API proves itself with one GET."""
    text, invoices = _demo_inputs()
    contract = build_contract(
        text,
        contract_id="NWL-2026",
        counterparty="Northwind Logistics Inc.",
        title="Master Services Agreement — Road Freight",
        currency="USD",
    )
    report = audit(contract, invoices, today=_dt.date(2026, 11, 27))
    payload = _report_payload(report)
    payload["note"] = (
        "Synthetic sample data. Obligations were extracted from the contract "
        "text by pattern, with no model involved."
    )
    return payload


@app.get("/api/demo/inputs")
def demo_inputs() -> dict:
    """The sample contract and invoices, so the web UI can prefill itself."""
    text, invoices = _demo_inputs()
    return {
        "contract": {
            "text": text,
            "contract_id": "NWL-2026",
            "counterparty": "Northwind Logistics Inc.",
            "title": "Master Services Agreement — Road Freight",
            "currency": "USD",
        },
        "invoices": [json.loads(i.model_dump_json()) for i in invoices],
        "today": "2026-11-27",
    }


@app.get("/api/rules")
def rules() -> dict:
    """What this service actually checks, and what each check needs."""
    from .rules import all_rules

    return {
        "count": len(all_rules()),
        "rules": [
            {
                "id": r.id,
                "title": r.title,
                "requires_clause": r.consumes.value if r.consumes else None,
                "measures": r.dimension,
                "claims_whole_invoice": r.claims_whole_invoice,
                "doc": (r.__doc__ or "").strip().split("\n")[0],
            }
            for r in all_rules()
        ],
    }


@app.post("/api/portfolio")
def portfolio(reqs: list[AuditRequest]) -> dict:
    """Audit several contracts and return the roll-up."""
    if not reqs:
        raise HTTPException(422, "send at least one contract")
    reports = [
        audit(_contract_from(r.contract), r.invoices, today=r.today) for r in reqs
    ]
    return {
        "summary": portfolio_summary(reports),
        "reports": [_report_payload(r) for r in reports],
    }


@app.exception_handler(ValueError)
def value_error_handler(_request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})
