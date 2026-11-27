"""Rendering findings into something a human can act on.

A finding is only worth the evidence attached to it. Every rendered claim here
carries the clause citation, the quoted contract language, the invoice and line
reference, and the arithmetic — because the first thing a vendor's account
manager asks is "where does it say that?", and an audit that cannot answer in
one line does not get paid.

Three renderers: a terminal summary, a Markdown dispute letter, and a
self-contained HTML pack. No PDF dependency; any browser prints the HTML.
"""

from __future__ import annotations

import datetime as _dt
import html
import json
from decimal import Decimal

from .models import AuditReport, Direction, Finding, Severity, money

# --------------------------------------------------------------------------- #
# terminal
# --------------------------------------------------------------------------- #

_SEV_MARK = {
    Severity.HIGH: "!!",
    Severity.MEDIUM: " !",
    Severity.LOW: " ·",
    Severity.INFO: " i",
}


def render_console(report: AuditReport, *, width: int = 92) -> str:
    """Compact terminal summary."""
    cur = report.currency
    lines: list[str] = []
    bar = "─" * width
    lines.append(bar)
    lines.append(f"ClauseLedger audit — {report.counterparty}")
    lines.append(
        f"{report.invoices_examined} invoice(s) · "
        f"{report.obligations_checked} obligation(s) · "
        f"{len(report.rules_run)} rule(s) run"
    )
    lines.append(bar)

    actionable = [f for f in report.sorted_findings() if f.direction is not Direction.INFORMATIONAL]
    informational = [f for f in report.sorted_findings() if f.direction is Direction.INFORMATIONAL]

    if not actionable:
        lines.append("No recoverable findings. Invoices match the contract terms checked.")
    for f in actionable:
        mark = _SEV_MARK[f.severity]
        # A zero-amount finding is a real deadline or opportunity, not a blank
        # row; "no claim" is clearer than an empty column.
        if f.amount_at_risk:
            amount = f"{f.amount_at_risk:>12,.2f} {cur}"
        else:
            amount = f"{'no claim':>12} {' ' * len(cur)}"
        where = f.invoice_number or "—"
        lines.append(f"{mark} {amount}  {f.title}")
        detail = f"      {f.clause_citation or '—'} · invoice {where}"
        if f.confidence < Decimal("1"):
            detail += f" · confidence {f.confidence}"
        lines.append(detail)

    lines.append(bar)
    lines.append(f"{'Recoverable':<26}{report.recoverable:>14,.2f} {cur}")
    lines.append(f"{'  confidence-weighted':<26}{report.weighted_recoverable:>14,.2f} {cur}")
    if report.exposure:
        lines.append(f"{'Exposure (we may owe)':<26}{report.exposure:>14,.2f} {cur}")
    if informational:
        lines.append(f"{len(informational)} informational item(s) not counted in the total")
    lines.append(bar)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# markdown dispute letter
# --------------------------------------------------------------------------- #

def render_markdown(report: AuditReport, *, our_name: str = "[Your company]") -> str:
    """A dispute pack in Markdown, ready to paste into an email."""
    cur = report.currency
    claims = [
        f for f in report.sorted_findings()
        if f.direction is Direction.RECOVERABLE and f.amount_at_risk > 0
    ]
    exposures = [f for f in report.sorted_findings() if f.direction is Direction.EXPOSURE]
    notes = [f for f in report.sorted_findings() if f.direction is Direction.INFORMATIONAL]

    out: list[str] = []
    out.append(f"# Billing review — {report.counterparty}")
    out.append("")
    out.append(
        f"**Prepared for** {our_name}  \n"
        f"**Date** {report.generated_at.date().isoformat()}  \n"
        f"**Scope** {report.invoices_examined} invoice(s) against "
        f"{report.obligations_checked} contract obligation(s)  \n"
        f"**Total claimed** {report.recoverable:,.2f} {cur}"
    )
    out.append("")

    if claims:
        out.append("## Summary of claims")
        out.append("")
        out.append(f"| # | Issue | Clause | Invoice | Amount ({cur}) |")
        out.append("|---|---|---|---|---|")
        for i, f in enumerate(claims, 1):
            out.append(
                f"| {i} | {f.title} | {f.clause_citation or '—'} | "
                f"{f.invoice_number or '—'} | {f.amount_at_risk:,.2f} |"
            )
        out.append(f"| | **Total** | | | **{report.recoverable:,.2f}** |")
        out.append("")

        out.append("## Detail")
        out.append("")
        for i, f in enumerate(claims, 1):
            out.append(f"### {i}. {f.title}")
            out.append("")
            out.append(f"- **Amount claimed:** {f.amount_at_risk:,.2f} {cur}")
            out.append(f"- **Contract reference:** {f.clause_citation or '—'}")
            if f.invoice_number:
                out.append(f"- **Invoice:** {f.invoice_number}")
            if f.line_ids:
                out.append(f"- **Lines:** {', '.join(f.line_ids)}")
            if f.confidence < Decimal("1"):
                out.append(
                    f"- **Confidence:** {f.confidence} "
                    f"(needs review before sending)"
                )
            out.append("")
            if f.source_quote:
                out.append("> " + f.source_quote.replace("\n", " ").strip())
                out.append("")
            out.append(f.explanation)
            out.append("")
            if f.recommended_action:
                out.append(f"**Action:** {f.recommended_action}")
                out.append("")
            if f.evidence:
                out.append("<details><summary>Working</summary>")
                out.append("")
                out.append("```json")
                out.append(json.dumps(f.evidence, indent=2, default=str))
                out.append("```")
                out.append("")
                out.append("</details>")
                out.append("")
    else:
        out.append("## Summary of claims")
        out.append("")
        out.append("No recoverable discrepancies were found in the documents reviewed.")
        out.append("")

    if exposures:
        out.append("## Our own exposure")
        out.append("")
        out.append(
            "These are not claims against the vendor. They are commitments or "
            "deadlines on our side that cost money if ignored."
        )
        out.append("")
        for f in exposures:
            amt = f" — {f.amount_at_risk:,.2f} {cur}" if f.amount_at_risk else ""
            cite = f" ({f.clause_citation})" if f.clause_citation else ""
            out.append(f"- **{f.title}**{amt}{cite}  \n  {f.explanation}")
            if f.source_quote:
                out.append(f"  \n  > {f.source_quote.replace(chr(10), ' ').strip()}")
            if f.recommended_action:
                out.append(f"  \n  *{f.recommended_action}*")
        out.append("")

    if notes:
        out.append("## Not claimed")
        out.append("")
        out.append(
            "Items deliberately excluded from the total — either already covered "
            "by a stronger claim above, or in the vendor's favour. Listed so the "
            "review is complete rather than flattering."
        )
        out.append("")
        for f in notes:
            out.append(f"- {f.title} ({f.clause_citation or f.rule_id})")
        out.append("")

    if report.skipped:
        out.append("## Not checked")
        out.append("")
        out.append(
            "No clause was found for these checks, so nothing was verified. "
            "A missing clause is not the same as a clean result."
        )
        out.append("")
        for s in report.skipped:
            out.append(f"- {s}")
        out.append("")

    out.append("---")
    out.append("")
    out.append(
        "*Generated by ClauseLedger. Every figure above traces to a contract "
        "clause and an invoice line; the working is shown so it can be checked "
        "rather than taken on trust.*"
    )
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# HTML pack
# --------------------------------------------------------------------------- #

_CSS = """
:root{--bg:#fbfbfa;--fg:#1b1b19;--muted:#6b6b66;--line:#e3e2dd;--card:#fff;
--high:#b3261e;--med:#9a6700;--low:#55606e;--ok:#1f6f43;--accent:#1b4965;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.6 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif;}
.wrap{max-width:900px;margin:0 auto;padding:40px 24px 80px;}
h1{font-size:26px;margin:0 0 4px;letter-spacing:-.01em}
h2{font-size:17px;margin:40px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.sub{color:var(--muted);font-size:13px;margin-bottom:28px}
.totals{display:flex;gap:14px;flex-wrap:wrap;margin:24px 0 8px}
.tile{flex:1 1 180px;background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:14px 16px}
.tile .k{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted)}
.tile .v{font-size:22px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums}
.f{background:var(--card);border:1px solid var(--line);border-left-width:3px;
border-radius:8px;padding:16px 18px;margin:12px 0}
.f.high{border-left-color:var(--high)}.f.medium{border-left-color:var(--med)}
.f.low{border-left-color:var(--low)}.f.info{border-left-color:var(--line)}
.f h3{margin:0 0 8px;font-size:15px;font-weight:600}
.meta{font-size:12px;color:var(--muted);margin-bottom:10px}
.meta span+span:before{content:"·";margin:0 7px}
.amt{float:right;font-weight:600;font-variant-numeric:tabular-nums}
blockquote{margin:10px 0;padding:8px 14px;border-left:2px solid var(--accent);
background:#f3f6f8;color:#2d3c47;font-size:13.5px;border-radius:0 6px 6px 0}
table{width:100%;border-collapse:collapse;font-size:13.5px;margin:8px 0}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line)}
th{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
tr.tot td{font-weight:600;border-top:2px solid var(--fg);border-bottom:none}
details{margin-top:10px;font-size:13px}summary{cursor:pointer;color:var(--muted)}
pre{background:#f4f4f1;border:1px solid var(--line);border-radius:6px;
padding:10px 12px;overflow:auto;font-size:12px}
.note{font-size:13px;color:var(--muted)}
footer{margin-top:48px;padding-top:16px;border-top:1px solid var(--line);
font-size:12px;color:var(--muted)}
@media print{body{background:#fff}.f,.tile{break-inside:avoid}}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
--bg:#1a1a18;--fg:#eceae4;--muted:#9a978f;--line:#33322e;--card:#222220;
--high:#f2998f;--med:#e3b341;--low:#9aa7b4;--ok:#5ec98a;--accent:#7fb3d3;}
:root:not([data-theme="light"]) blockquote{background:#23303a;color:#cfe0ea}
:root:not([data-theme="light"]) pre{background:#1f1f1d}}
"""


def render_html(report: AuditReport, *, our_name: str = "[Your company]") -> str:
    """A self-contained HTML dispute pack. Print to PDF from any browser."""
    e = html.escape
    cur = e(report.currency)
    claims = [
        f for f in report.sorted_findings()
        if f.direction is Direction.RECOVERABLE and f.amount_at_risk > 0
    ]
    exposures = [f for f in report.sorted_findings() if f.direction is Direction.EXPOSURE]
    notes = [f for f in report.sorted_findings() if f.direction is Direction.INFORMATIONAL]

    p: list[str] = []
    p.append("<!doctype html><html lang='en'><head><meta charset='utf-8'>")
    p.append("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    p.append(f"<title>Billing review — {e(report.counterparty)}</title>")
    p.append(f"<style>{_CSS}</style></head><body><div class='wrap'>")

    p.append(f"<h1>Billing review — {e(report.counterparty)}</h1>")
    p.append(
        f"<div class='sub'>Prepared for {e(our_name)} · "
        f"{report.generated_at.date().isoformat()} · "
        f"{report.invoices_examined} invoice(s) · "
        f"{report.obligations_checked} obligation(s) · "
        f"{len(report.rules_run)} rule(s) run</div>"
    )

    p.append("<div class='totals'>")
    p.append(
        f"<div class='tile'><div class='k'>Recoverable</div>"
        f"<div class='v'>{report.recoverable:,.2f}</div><div class='k'>{cur}</div></div>"
    )
    p.append(
        f"<div class='tile'><div class='k'>Confidence-weighted</div>"
        f"<div class='v'>{report.weighted_recoverable:,.2f}</div>"
        f"<div class='k'>{cur}</div></div>"
    )
    p.append(
        f"<div class='tile'><div class='k'>Our exposure</div>"
        f"<div class='v'>{report.exposure:,.2f}</div><div class='k'>{cur}</div></div>"
    )
    p.append(
        f"<div class='tile'><div class='k'>Findings</div>"
        f"<div class='v'>{len(claims)}</div><div class='k'>claims</div></div>"
    )
    p.append("</div>")

    if claims:
        p.append("<h2>Summary of claims</h2><table><thead><tr><th>#</th><th>Issue</th>"
                 f"<th>Clause</th><th>Invoice</th><th class='n'>Amount ({cur})</th>"
                 "</tr></thead><tbody>")
        for i, f in enumerate(claims, 1):
            p.append(
                f"<tr><td>{i}</td><td>{e(f.title)}</td>"
                f"<td>{e(f.clause_citation or '—')}</td>"
                f"<td>{e(f.invoice_number or '—')}</td>"
                f"<td class='n'>{f.amount_at_risk:,.2f}</td></tr>"
            )
        p.append(
            f"<tr class='tot'><td></td><td>Total</td><td></td><td></td>"
            f"<td class='n'>{report.recoverable:,.2f}</td></tr>"
        )
        p.append("</tbody></table>")

        p.append("<h2>Detail</h2>")
        for i, f in enumerate(claims, 1):
            p.append(_html_finding(i, f, cur))
    else:
        p.append("<h2>Summary of claims</h2><p>No recoverable discrepancies were found "
                 "in the documents reviewed.</p>")

    if exposures:
        p.append("<h2>Our own exposure</h2>")
        p.append("<p class='note'>Not claims against the vendor — commitments and "
                 "deadlines on our side that cost money if ignored.</p>")
        for f in exposures:
            p.append(_html_finding(None, f, cur))

    if notes:
        p.append("<h2>Not claimed</h2>")
        p.append("<p class='note'>Excluded from the total: already covered by a stronger "
                 "claim above, or in the vendor's favour. Listed so the review is "
                 "complete rather than flattering.</p><ul>")
        for f in notes:
            p.append(f"<li>{e(f.title)} <span class='note'>"
                     f"({e(f.clause_citation or f.rule_id)})</span></li>")
        p.append("</ul>")

    if report.skipped:
        p.append("<h2>Not checked</h2>")
        p.append("<p class='note'>No clause was found for these checks, so nothing was "
                 "verified. A missing clause is not a clean result.</p><ul>")
        for s in report.skipped:
            p.append(f"<li class='note'>{e(s)}</li>")
        p.append("</ul>")

    p.append(
        "<footer>Generated by ClauseLedger. Every figure traces to a contract clause "
        "and an invoice line; the working is shown so it can be checked rather than "
        "taken on trust.</footer>"
    )
    p.append("</div></body></html>")
    return "".join(p)


def _html_finding(index: int | None, f: Finding, cur: str) -> str:
    e = html.escape
    num = f"{index}. " if index is not None else ""
    out = [f"<div class='f {f.severity.value}'>"]
    if f.amount_at_risk:
        out.append(f"<div class='amt'>{f.amount_at_risk:,.2f} {cur}</div>")
    out.append(f"<h3>{num}{e(f.title)}</h3>")

    meta = []
    if f.clause_citation:
        meta.append(f"<span>{e(f.clause_citation)}</span>")
    if f.invoice_number:
        meta.append(f"<span>invoice {e(f.invoice_number)}</span>")
    if f.line_ids:
        meta.append(f"<span>line{'s' if len(f.line_ids) > 1 else ''} "
                    f"{e(', '.join(f.line_ids))}</span>")
    if f.confidence < Decimal("1"):
        meta.append(f"<span>confidence {f.confidence}</span>")
    if meta:
        out.append(f"<div class='meta'>{''.join(meta)}</div>")

    if f.source_quote:
        out.append(f"<blockquote>{e(f.source_quote.strip())}</blockquote>")
    out.append(f"<p>{e(f.explanation)}</p>")
    if f.recommended_action:
        out.append(f"<p><strong>Action:</strong> {e(f.recommended_action)}</p>")
    if f.evidence:
        out.append("<details><summary>Working</summary><pre>")
        out.append(e(json.dumps(f.evidence, indent=2, default=str)))
        out.append("</pre></details>")
    out.append("</div>")
    return "".join(out)


def render_json(report: AuditReport) -> str:
    """Full report as JSON, for piping into another system."""
    payload = json.loads(report.model_dump_json())
    payload["totals"] = {
        "recoverable": str(report.recoverable),
        "weighted_recoverable": str(report.weighted_recoverable),
        "exposure": str(report.exposure),
    }
    return json.dumps(payload, indent=2, default=str)
