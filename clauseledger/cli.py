"""Command line interface.

Designed to be run on a schedule, not just by hand. ``audit --fail-over`` exits
non-zero when new leakage crosses a threshold, which is the difference between
a tool you remember to run once a year and one that catches a dead surcharge in
the month it starts recurring.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .disputes import render_console, render_html, render_json, render_markdown
from .engine import audit
from .extract import PatternExtractor, TermSheet, build_contract, parse_clauses
from .models import Invoice

HERE = Path(__file__).resolve().parent
SAMPLES = HERE.parent / "samples"


def _load_invoices(patterns: list[str]) -> list[Invoice]:
    paths: list[str] = []
    for pat in patterns:
        if os.path.isdir(pat):
            paths.extend(sorted(glob.glob(os.path.join(pat, "*.json"))))
        elif any(ch in pat for ch in "*?["):
            # A glob that matches nothing is an empty selection, not a missing
            # file; reporting it as "cannot open *.json" is just confusing.
            paths.extend(sorted(glob.glob(pat)))
        else:
            paths.append(pat)
    if not paths:
        raise SystemExit(f"no invoice files matched: {' '.join(patterns)}")

    invoices: list[Invoice] = []
    for path in paths:
        try:
            raw = json.loads(Path(path).read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"{path}: {exc}") from exc
        items = raw if isinstance(raw, list) else [raw]
        for item in items:
            item.setdefault("source_path", path)
            try:
                invoices.append(Invoice(**item))
            except Exception as exc:
                raise SystemExit(f"{path}: not a valid invoice — {exc}") from exc
    return invoices


def _parse_date(text: str | None) -> _dt.date | None:
    if not text:
        return None
    try:
        return _dt.date.fromisoformat(text)
    except ValueError as exc:
        raise SystemExit(f"--today must be YYYY-MM-DD, got {text!r}") from exc


def _build(args: argparse.Namespace):
    contract_path = Path(args.contract)
    if not contract_path.exists():
        raise SystemExit(f"contract not found: {contract_path}")
    text = contract_path.read_text()

    extractor = PatternExtractor()
    if getattr(args, "terms", None):
        terms_path = Path(args.terms)
        if not terms_path.exists():
            raise SystemExit(f"term sheet not found: {terms_path}")
        extractor = TermSheet.from_json(terms_path.read_text())

    return build_contract(
        text,
        contract_id=args.contract_id or contract_path.stem,
        counterparty=args.counterparty or contract_path.stem.replace("_", " ").title(),
        currency=args.currency,
        effective_from=_parse_date(getattr(args, "effective_from", None)),
        effective_to=_parse_date(getattr(args, "effective_to", None)),
        extractor=extractor,
        source_path=str(contract_path),
    )


def cmd_terms(args: argparse.Namespace) -> int:
    """Show what was read out of the contract, before any audit runs."""
    contract = _build(args)
    if args.format == "json":
        print(json.dumps(
            [json.loads(o.model_dump_json()) for o in contract.obligations],
            indent=2,
        ))
        return 0

    print(f"{contract.counterparty} — {len(contract.clauses)} clauses, "
          f"{len(contract.obligations)} obligations")
    print(f"term {contract.effective_from or '?'} .. {contract.effective_to or '?'}"
          f"   auto-renews: {'yes' if contract.auto_renews else 'no'}")
    print("─" * 88)
    if not contract.obligations:
        print("Nothing checkable was extracted. Supply a term sheet with --terms,")
        print("or check that the contract uses numbered clauses.")
        return 0
    for o in contract.obligations:
        window = ""
        if o.valid_from or o.valid_to:
            window = f"  [{o.valid_from or '—'} .. {o.valid_to or '—'}]"
        print(f"  {o.kind.value:19} §{o.clause_section:<7} conf {o.confidence}{window}")
        print(f"      {json.dumps(o.params, default=str)}")
        if o.source_quote:
            quote = o.source_quote if len(o.source_quote) <= 110 else o.source_quote[:107] + "..."
            print(f"      “{quote}”")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    contract = _build(args)
    invoices = _load_invoices(args.invoices)
    report = audit(contract, invoices, today=_parse_date(args.today))

    renderers = {
        "console": render_console,
        "markdown": render_markdown,
        "html": render_html,
        "json": render_json,
    }
    kw = {} if args.format in ("console", "json") else {"our_name": args.our_name}
    output = renderers[args.format](report, **kw)

    if args.out:
        Path(args.out).write_text(output)
        print(f"wrote {args.format} report to {args.out}", file=sys.stderr)
        print(
            f"{report.recoverable:,.2f} {report.currency} recoverable across "
            f"{len(report.findings)} finding(s)",
            file=sys.stderr,
        )
    else:
        print(output)

    if args.fail_over is not None:
        try:
            threshold = Decimal(str(args.fail_over))
        except InvalidOperation:
            raise SystemExit(f"--fail-over must be a number, got {args.fail_over!r}")
        if report.recoverable > threshold:
            print(
                f"FAIL: recoverable {report.recoverable:,.2f} exceeds threshold "
                f"{threshold:,.2f}",
                file=sys.stderr,
            )
            return 2
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Audit the bundled sample contract so the tool proves itself immediately."""
    contract_path = SAMPLES / "contracts" / "northwind_logistics.md"
    if not contract_path.exists():
        raise SystemExit(
            "sample data not found — run from a source checkout, or use "
            "`clauseledger audit` with your own files"
        )
    contract = build_contract(
        contract_path.read_text(),
        contract_id="NWL-2026",
        counterparty="Northwind Logistics Inc.",
        title="Master Services Agreement — Road Freight",
        currency="USD",
        source_path=str(contract_path),
    )
    invoices = _load_invoices([str(SAMPLES / "invoices")])
    report = audit(contract, invoices, today=_parse_date(args.today) or _dt.date(2026, 11, 27))

    if args.format == "console":
        print(render_console(report))
        print()
        print("The sample data is synthetic. Every figure above is reproducible:")
        print(f"  clauseledger terms --contract {contract_path}")
        return 0
    out = {"console": render_console, "markdown": render_markdown,
           "html": render_html, "json": render_json}[args.format]
    kw = {} if args.format in ("console", "json") else {"our_name": args.our_name}
    text = out(report, **kw)
    if args.out:
        Path(args.out).write_text(text)
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        print(text)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        raise SystemExit("serving needs uvicorn: pip install 'clauseledger[web]'")
    from .api import app

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def cmd_clauses(args: argparse.Namespace) -> int:
    """Print how the contract was segmented — the first thing to check when a
    clause was not picked up."""
    text = Path(args.contract).read_text()
    for c in parse_clauses(text):
        body = c.text[len(c.heading):].strip().replace("\n", " ")
        if len(body) > 100:
            body = body[:97] + "..."
        print(f"  §{c.section:<8} {c.heading[:46]:48} {body}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="clauseledger",
        description=(
            "Audit invoices against the contract that governs them. "
            "Finds rate drift, dead surcharges, uninvoked rebates and missed "
            "credits, and cites the clause for each one."
        ),
    )
    sub = p.add_subparsers(dest="command", required=True)

    def contract_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--contract", required=True, help="contract file (.md or .txt)")
        sp.add_argument("--contract-id", default=None)
        sp.add_argument("--counterparty", default=None)
        sp.add_argument("--currency", default="USD")
        sp.add_argument("--effective-from", default=None, help="YYYY-MM-DD")
        sp.add_argument("--effective-to", default=None, help="YYYY-MM-DD")
        sp.add_argument(
            "--terms",
            default=None,
            help="JSON term sheet to use instead of extracting from the text",
        )

    a = sub.add_parser("audit", help="audit invoices against a contract")
    contract_args(a)
    a.add_argument("--invoices", required=True, nargs="+",
                   help="invoice JSON files, globs, or a directory")
    a.add_argument("--format", choices=["console", "markdown", "html", "json"],
                   default="console")
    a.add_argument("--out", default=None, help="write to a file instead of stdout")
    a.add_argument("--our-name", default="[Your company]")
    a.add_argument("--today", default=None, help="YYYY-MM-DD; fixes 'now' for reproducibility")
    a.add_argument("--fail-over", default=None, metavar="AMOUNT",
                   help="exit 2 if recoverable exceeds AMOUNT (for scheduled runs)")
    a.set_defaults(func=cmd_audit)

    t = sub.add_parser("terms", help="show the obligations extracted from a contract")
    contract_args(t)
    t.add_argument("--format", choices=["console", "json"], default="console")
    t.set_defaults(func=cmd_terms)

    c = sub.add_parser("clauses", help="show how a contract was segmented")
    c.add_argument("--contract", required=True)
    c.set_defaults(func=cmd_clauses)

    d = sub.add_parser("demo", help="audit the bundled sample contract")
    d.add_argument("--format", choices=["console", "markdown", "html", "json"],
                   default="console")
    d.add_argument("--out", default=None)
    d.add_argument("--our-name", default="[Your company]")
    d.add_argument("--today", default=None)
    d.set_defaults(func=cmd_demo)

    s = sub.add_parser("serve", help="run the web UI and JSON API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8077)
    s.set_defaults(func=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
