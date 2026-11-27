# ClauseLedger

**Audit invoices against the contract that governs them.** Finds rate drift,
dead surcharges, rebates nobody invoked and credits nobody claimed — and cites
the clause for every figure.

[![tests](https://github.com/Krishna-44/clauseledger/actions/workflows/ci.yml/badge.svg)](https://github.com/Krishna-44/clauseledger/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

```
$ clauseledger demo
────────────────────────────────────────────────────────────────────────────────────
ClauseLedger audit — Northwind Logistics Inc.
6 invoice(s) · 21 obligation(s) · 13 rule(s) run
────────────────────────────────────────────────────────────────────────────────────
!!    15,000.00 USD  Dry van linehaul: billed 1250 against cap 1100
      §4.2 Rate Card · invoice INV-2026-0214 · confidence 0.8
!!    14,580.00 USD  Volume rebate of 3% earned but not credited
      §5.4 Volume Rebate · invoice — · confidence 0.85
!!     8,400.00 USD  Reefer linehaul: billed 1560 against cap 1420
      §4.2 Rate Card · invoice INV-2026-0316 · confidence 0.8
!!     4,180.00 USD  Expired surcharge still billed: Fuel surcharge
      §7.1 Fuel Surcharge · invoice INV-2026-0415 · confidence 0.8
!!     2,712.50 USD  Invoice number INV-2026-0220 submitted 2 times
      — · invoice INV-2026-0220
!!     1,850.00 USD  Unauthorised surcharge: Security surcharge
      — · invoice INV-2026-0316 · confidence 0.8
!!       300.00 USD  Residential delivery: billed 60 against cap 45.00
      §8.1 Accessorial Table · invoice INV-2026-0214 · confidence 0.8
!!       200.00 USD  Expedited handling: line total off by 200.00
      — · invoice INV-2026-0316
!!     no claim      Notice window for Northwind Logistics Inc. closed 56 days ago
      §12.3 Term and Renewal · invoice — · confidence 0.9
 !    87,483.17 USD  On pace to miss the minimum commitment by 87,483.17 USD
      §9.3 Minimum Volume Commitment · invoice — · confidence 0.8
 !     5,252.00 USD  On-time delivery of 94.2% breached the 97% target
      §6.1 Service Levels · invoice INV-2026-0415 · confidence 0.8
 ...
────────────────────────────────────────────────────────────────────────────────────
Recoverable                    59,587.25 USD
  confidence-weighted          48,259.74 USD
Exposure (we may owe)          87,483.17 USD
3 informational item(s) not counted in the total
────────────────────────────────────────────────────────────────────────────────────
```

---

## The gap this fills

Three categories of tool exist, and none of them talk to each other.

| | Reads the contract | Reads the invoice | Cost |
|---|---|---|---|
| **CLM** (Ironclad, Icertis, Concord) | yes | **no** | $30k–200k/yr, or $399+/mo |
| **AP automation** (Bill.com, Ramp, Coupa) | **no** | yes | per-user SaaS |
| **Recovery audit firms** | yes | yes | **25–50% of what they recover** |

The firms do close the loop — retroactively, on contingency. And that fee
structure shapes what they look for. As one practitioner guide puts it,
contingency auditors are *"structurally motivated to find and close duplicate
payments and simple overbilling, rather than to fix the rate card or
accessorial table producing the drift every month."*

The findings that need the contract, not just the ledger, are the ones that get
missed. Spotting a rebate clause never invoked, or a surcharge that outlived
its trigger condition, *"requires reading the contract, not just the ledger."*

**ClauseLedger joins the clause to the ledger, continuously, and shows its
working.** It turns contract terms into machine-checkable obligations, audits
every invoice line against them, and produces a dispute pack where each figure
carries the clause reference, the quoted contract language, the invoice line
and the arithmetic.

---

## Quickstart

```bash
git clone https://github.com/Krishna-44/clauseledger.git
cd clauseledger
pip install -e ".[dev]"
```

```bash
clauseledger demo
```

Then on your own documents:

```bash
clauseledger terms  --contract contracts/vendor.md
```

```bash
clauseledger audit --contract contracts/vendor.md --invoices invoices/ --format html --out pack.html
```

Run `terms` first. It prints exactly what was read out of the contract, so you
can see what will be checked before you trust a number.

The web UI and JSON API:

```bash
clauseledger serve
```

---

## What it checks

Fourteen rules over eleven kinds of contract obligation. Each rule declares the
clause type it needs; if the contract has no such clause, the rule is reported
as **not checked** rather than passing silently.

| Rule | Finds |
|---|---|
| `rate_cap` | Unit price above the contracted ceiling |
| `escalator_cap` | Price increase steeper than the escalator permits |
| `price_freeze` | Any increase during a price-hold period |
| `off_rate_card` | Items billed that appear nowhere in the rate card |
| `surcharge` | Surcharges unauthorised, expired, or above their cap |
| `volume_rebate` | Rebates the volume earned but nobody credited |
| `sla_credit` | Service credits owed for a missed target |
| `min_commitment` | Spend on pace to miss a committed minimum |
| `payment_discount` | Early-payment discounts earned but not deducted |
| `notice_period` | Renewal notice windows open, closing, or missed |
| `uom_basis` | Billed in a different unit from the one priced |
| `tax_rate` | Tax applied at the wrong rate, in either direction |
| `line_math` | qty × price ≠ line total; lines ≠ invoice total |
| `duplicate_invoice` | The same charge arriving twice |

`clauseledger serve` then `GET /api/rules` returns this list from the code
itself.

---

## Design decisions that matter

These are the choices that separate a credible audit from a long list.

**It refuses to double-count.** If a rate cap says a line is 150 over and an
escalator cap says the same line is 90 over, that is two arguments for one
overcharge — not 240 of leakage. Each rule declares the *dimension* of money it
measures; the engine keeps the strongest claim per (dimension, line) and demotes
the rest to informational, carrying a note naming what superseded them. The
weaker argument stays in the report as a fallback position. In the sample, two
escalator findings worth 13,640 are suppressed this way.

**A whole-invoice claim absorbs its line items.** A duplicate invoice is
disputed in full, so a rate overcharge on that same document is money already
inside the claim. Counting both would inflate the total with charges that exist
only once.

**A renewal commitment is not a loss.** Missing a notice window commits you to
another term — but you receive a term of service for that money. Quoting a year
of spend as "at risk" would dwarf every real finding, so the renewal rule claims
**zero** and reports the committed value as context. The cost it names is the
real one: leakage found in this report now repeats for a further term.

**Commitments are judged on pace, not raw total.** Comparing a full-year minimum
against four months of invoices always shows a shortfall — an alarm that fires
every time and so gets ignored. The rule pro-rates by elapsed term and reports
the *projected* miss.

**Under-charged tax is our exposure, not a saving.** Findings carry a direction:
`recoverable` (the vendor owes us), `exposure` (we owe, or will), or
`informational`. The three totals are reported separately and never added.

**Confidence is carried, not hidden.** An unlisted line item is frequently
legitimate ad-hoc work, so `off_rate_card` reports at 0.5 confidence. Reports
show both the headline total and a confidence-weighted figure — the first is
what to claim, the second what to forecast.

**Money is `Decimal` everywhere.** An auditor that accumulates float error is an
auditor nobody can take to a vendor. JSON output serialises amounts as exact
strings for the same reason.

**Audits are reproducible.** No rule touches the network, and `--today` fixes
"now". The same documents always produce the same dispute pack — which is what
makes the sample figures above safe to pin in a test.

---

## How contracts are read

Three paths, in increasing order of trust.

**`PatternExtractor` (default)** — deterministic, offline, no API key. It reads
clearly drafted clauses and attaches a confidence score to each obligation.
It handles the forms contracts actually use: rate cards as bulleted lists and
pipe tables, legal number drafting (`ninety (90) days`, `five percent (5%)`),
validity windows (`expires on 31 March 2026`), and cross-references (`the rates
in clause 4.2` — whose dot ends a naive sentence-bounded match and silently
loses the escalator cap).

It also distinguishes things a regex conflates. "Thirty days' notice before a
rate change" and "ninety days' notice before the term ends" look identical;
treating both as renewal notices turns every price-review clause into a fake
auto-renewal alarm. Notice periods are tagged with their purpose and only
renewal notices reach the renewal rule.

**`LLMExtractor`** — the seam for messy real-world paper. Takes any callable
mapping a prompt to text, so the package depends on no vendor SDK and stays
runnable offline. Output is validated against the obligation schema, anything
unparseable is dropped rather than guessed at, and confidence is capped below
certainty: a model reading a contract is evidence, not proof.

**`TermSheet`** — hand-authored obligations in JSON, for when nothing should be
guessed. Accepts the same shape the extractors emit, so you can export what was
extracted, correct it, and feed it back as ground truth:

```bash
clauseledger terms --contract vendor.md --format json > terms.json
# edit terms.json
clauseledger audit --contract vendor.md --terms terms.json --invoices invoices/
```

### Honest limits

- The pattern extractor reads **clearly drafted clauses**. It will miss terms
  buried in badly drafted prose, and it is built to under-claim rather than
  invent an obligation that is not there. `clauseledger terms` exists so you can
  see what it found before trusting it; `clauseledger clauses` shows the
  segmentation when a clause was not picked up at all.
- **Input is text and structured JSON.** There is no PDF or OCR layer — bring
  your own text extraction. Invoices arrive as JSON in the shape of
  `models.Invoice` (see `samples/invoices/`), which is what an AP system or ERP
  export can produce.
- **Contracts need numbered clauses** (`4.2`, `## 7.1`) for citations to mean
  anything. Unnumbered prose parses as a single clause.
- **A finding is a question, not a verdict.** Every claim carries the clause,
  the quote and the arithmetic precisely so a human can check it. Nothing here
  is legal advice, and `off_rate_card`, `uom_basis` and probable-duplicate
  findings in particular are flagged for review, not for sending.
- The bundled sample is **synthetic**. Every figure in it is reproducible from
  the two commands in Quickstart.

---

## Architecture

```
clauseledger/
  models.py        Contract · Clause · Obligation · Invoice · Finding · AuditReport
  extract.py       clause segmentation → obligations (pattern | LLM | term sheet)
  rules/
    base.py        Rule protocol, registry, matching helpers
    pricing.py     rate caps, escalators, price holds, off-rate-card
    entitlements.py surcharges, rebates, SLA credits, commitments
    hygiene.py     arithmetic, duplicates, unit basis, tax
    terms.py       payment discounts, renewal notice
  engine.py        orchestration, overlap suppression, subsumption
  disputes.py      console · Markdown · self-contained HTML · JSON
  api.py           FastAPI, stateless
  cli.py           audit · terms · clauses · demo · serve
  web/index.html   single-page UI, no build step
```

A rule is a pure function from (contract, invoices) to findings. It never
mutates its inputs and never touches the network — which is what makes the audit
reproducible. A broken rule is recorded in the report's `skipped` list rather
than voiding the whole audit; `strict=True` re-raises during development.

Adding a clause type touches one module:

```python
from clauseledger.rules import Rule, RuleContext, register
from clauseledger.models import ObligationKind, Severity

@register
class MyRule(Rule):
    id = "my_rule"
    consumes = ObligationKind.RATE_CAP
    dimension = "unit_price_excess"   # competes with other claims on this axis

    def run(self, ctx: RuleContext):
        for ob in ctx.obligations(self.consumes):
            ...
            yield ctx.finding(rule_id=self.id, title=..., severity=Severity.HIGH,
                              explanation=..., obligation=ob, invoice=inv,
                              line_ids=[line.id], amount_at_risk=...)
```

---

## Library use

```python
from clauseledger import audit, build_contract, Invoice

contract = build_contract(
    open("vendor.md").read(),
    contract_id="ACME-2026",
    counterparty="Acme Freight Ltd",
    currency="USD",
)
report = audit(contract, invoices, today=date(2026, 11, 27))

print(report.recoverable)            # Decimal('59587.25')
print(report.weighted_recoverable)   # discounted by confidence
print(report.exposure)               # what we may owe — never netted off

for f in report.sorted_findings():
    print(f.amount_at_risk, f.clause_citation, f.title)
```

Several contracts at once:

```python
from clauseledger import audit_many, portfolio_summary

reports = audit_many([(c1, inv1), (c2, inv2)])   # ranked by recoverable
portfolio_summary(reports)                        # totals, grouped by rule
```

---

## Running on a schedule

The point of auditing continuously rather than retroactively is catching a dead
surcharge in the month it starts recurring. `--fail-over` exits `2` when
recoverable leakage crosses a threshold, so this works as a cron job or a CI
step:

```bash
clauseledger audit --contract vendor.md --invoices invoices/ --fail-over 500 --format html --out pack.html
```

---

## API

`clauseledger serve` — stateless. Documents arrive in the request, the audit
runs in memory, the report goes back. For a tool whose job is reading
commercially sensitive paper, not storing it is a feature.

| Endpoint | Purpose |
|---|---|
| `GET /` | web UI |
| `GET /api/rules` | what this service checks |
| `POST /api/clauses` | how a contract was segmented |
| `POST /api/terms` | obligations extracted, before auditing |
| `POST /api/audit` | findings and totals as JSON |
| `POST /api/audit/html` · `/markdown` | dispute pack |
| `POST /api/portfolio` | several contracts, rolled up |
| `GET /api/demo` | the sample audit, in one GET |

Interactive docs at `/docs`.

---

## Tests

```bash
pytest
```

264 tests. Every rule has two assertions: it finds the money when the invoice
breaches the term, **and it stays silent when the invoice complies** — the
second matters more, because a checker that fires on clean invoices gets
switched off within a week.

`tests/test_samples.py` pins the headline figures quoted in this README. If a
rule change moves them, the test fails and the README gets updated with it
rather than drifting quietly out of date.

---

## Licence

MIT
