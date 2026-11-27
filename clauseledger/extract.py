"""Turning contract prose into obligations.

Two extractors ship here.

:class:`PatternExtractor` is the default. It is deterministic, offline, and
needs no API key, which is what makes the test suite meaningful and the audit
reproducible. It reads clearly drafted clauses well and says so with a
confidence score; it will miss terms buried in badly drafted prose, and it is
built to under-claim rather than invent an obligation that is not there.

:class:`LLMExtractor` is the seam for messy real-world paper. It takes any
callable that maps a prompt to JSON, so the package never depends on a
particular vendor, and every obligation it returns is marked with its own
confidence so a human reviews before anything is disputed.

A :class:`TermSheet` is the third path: hand-written obligations in YAML/JSON
for when you want exact control and no guessing at all.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from decimal import Decimal
from typing import Any, Callable, Iterator, Protocol

from .models import Clause, Contract, Obligation, ObligationKind

# --------------------------------------------------------------------------- #
# clause segmentation
# --------------------------------------------------------------------------- #

_SECTION_RE = re.compile(
    r"""^\s*
    (?:\#{1,6}\s*)?            # optional markdown heading
    (?:§\s*)?                  # optional section mark
    (\d+(?:\.\d+)*)            # 1  or  4.2  or  4.2.1
    [.)]?\s+
    (.{0,120}?)\s*$            # heading text
    """,
    re.VERBOSE,
)

_MONTHS = {
    m.lower(): i
    for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"], start=1
    )
}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})


#: Month names, so a wrapped date is never mistaken for a section heading.
_MONTH_WORDS = re.compile(
    r"^(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", re.I
)


def parse_clauses(text: str) -> list[Clause]:
    """Split a contract into numbered clauses.

    A numbered line is only a heading if it could not be a continuation of the
    sentence above it. Contract text wraps, and "...and ending on\n20 December
    2026." looks exactly like a section 20 headed "December 2026" — which cuts
    the sentence in half and takes the term's end date with it. A blank line
    ends a paragraph, and an explicit markdown heading always counts.

    Anything before the first numbered section is returned as clause ``0``
    (the preamble), so no text is silently dropped.
    """
    clauses: list[Clause] = []
    current: dict[str, Any] | None = None
    preamble: list[str] = []
    closed = True

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            closed = True
            (current["body"] if current else preamble).append(raw)
            continue

        m = _SECTION_RE.match(raw)
        if (
            m
            and (closed or stripped.startswith("#"))
            and not stripped.startswith(("-", "*", "|"))
        ):
            section, heading = m.group(1), m.group(2).strip()
            # A line such as "4.2 1,100 per tonne" is data, not a heading, and a
            # bare integer needs a title-cased heading to be believable.
            if (
                heading
                and not re.match(r"^[\d,.\s%]+$", heading)
                and not _MONTH_WORDS.match(heading)
                and ("." in section or heading[:1].isupper())
            ):
                if current:
                    clauses.append(_finish(current))
                current = {"section": section, "heading": heading, "body": []}
                closed = heading.endswith((".", ":"))
                continue

        (current["body"] if current else preamble).append(raw)
        closed = stripped.endswith((".", ":", ";"))

    if current:
        clauses.append(_finish(current))

    pre = "\n".join(preamble).strip()
    if pre:
        clauses.insert(0, Clause(section="0", heading="Preamble", text=pre))
    return clauses


def _finish(acc: dict[str, Any]) -> Clause:
    body = "\n".join(acc["body"]).strip()
    text = f"{acc['heading']}\n{body}".strip() if body else acc["heading"]
    return Clause(section=acc["section"], heading=acc["heading"], text=text)


# --------------------------------------------------------------------------- #
# small parsers
# --------------------------------------------------------------------------- #

def parse_date(text: str) -> _dt.date | None:
    """Parse the date formats contracts actually use."""
    text = text.strip()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        try:
            return _dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    # 31 March 2026  /  31st March, 2026
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9}),?\s+(\d{4})", text)
    if m and m[2].lower() in _MONTHS:
        try:
            return _dt.date(int(m[3]), _MONTHS[m[2].lower()], int(m[1]))
        except ValueError:
            return None
    # March 31, 2026
    m = re.search(r"([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", text)
    if m and m[1].lower() in _MONTHS:
        try:
            return _dt.date(int(m[3]), _MONTHS[m[1].lower()], int(m[2]))
        except ValueError:
            return None
    return None


def parse_number(text: str) -> Decimal | None:
    """Pull a number out of prose, preferring the parenthetical digits.

    Contracts write "ninety (90) days", so ``(90)`` is the reliable signal.
    """
    m = re.search(r"\(\s*([\d,]+(?:\.\d+)?)\s*\)", text)
    if m:
        return Decimal(m[1].replace(",", ""))
    m = re.search(r"([\d,]+(?:\.\d+)?)", text)
    if m:
        return Decimal(m[1].replace(",", ""))
    return None


_CURRENCY = r"(?:USD|INR|EUR|GBP|Rs\.?|\$|₹|€|£)"
_NUM = r"([\d,]+(?:\.\d+)?)"
#: Matches ``5%``, ``5 percent`` and the legal-drafting form ``five percent (5%)``,
#: always capturing the digits rather than the spelled-out word.
_PCT = (
    r"(?:[A-Za-z][A-Za-z-]{2,14}\s+(?:per\s*cent|percent)\s*)?"
    r"\(?\s*([\d]+(?:\.\d+)?)\s*(?:%|per\s*cent|percent)\s*\)?"
)


#: A gap that may cross a cross-reference but not a sentence boundary.
#: Contracts are dense with references like "the rates in clause 4.2", and a
#: plain ``(?:[^.;]|\.(?=\d))`` gap stops dead at the dot inside "4.2" — which silently loses
#: the escalator cap in a clause that plainly states one.
_GAP = r"(?:[^.;]|\.(?=\d))"


def _d(raw: str) -> Decimal:
    return Decimal(raw.replace(",", ""))


def _basis_from_rate(params: dict[str, Any], quote: str) -> Iterator[tuple]:
    """A rate quoted "per tonne" also settles the unit the item is billed in.

    Pricing and billing basis are the same sentence in every rate card, so one
    clause yields two obligations: what a unit may cost, and what counts as a
    unit. Confidence is lower than the rate cap itself because the basis is
    implied by the drafting rather than stated as a rule of its own.
    """
    uom = params.get("uom")
    if not uom:
        return
    basis: dict[str, Any] = {"uom": uom}
    for key in ("sku", "description_match", "description_regex"):
        if params.get(key):
            basis[key] = params[key]
    if len(basis) < 2:
        return  # a blanket basis for every line would be meaningless
    yield ObligationKind.UOM_BASIS, basis, quote, "0.7"


def _segments(text: str) -> list[str]:
    """Split clause body into lines, then sentences.

    Patterns that capture a free-text item name must run on a bounded span.
    Scanning a whole collapsed clause lets an item name run backwards across a
    line break and absorb the end of the previous rate-card row.
    """
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for sentence in re.split(r"(?<=[.;])\s+", line):
            sentence = re.sub(r"\s+", " ", sentence).strip()
            if sentence:
                out.append(sentence)
    return out


# --------------------------------------------------------------------------- #
# extractor protocol
# --------------------------------------------------------------------------- #

class ObligationExtractor(Protocol):
    name: str

    def extract(self, clauses: list[Clause]) -> list[Obligation]: ...


class PatternExtractor:
    """Deterministic, offline clause reader.

    Each pattern is paired with a confidence that reflects how specific the
    phrasing has to be to trigger it. High-confidence patterns require an
    explicit cap word ("shall not exceed", "capped at"); looser ones are
    emitted at lower confidence so the report shows them as needing review
    rather than as settled fact.
    """

    name = "pattern"

    def extract(self, clauses: list[Clause]) -> list[Obligation]:
        out: list[Obligation] = []
        counter = 0
        for clause in clauses:
            for kind, params, quote, conf in self._scan(clause):
                counter += 1
                valid_from = params.pop("_valid_from", None)
                valid_to = params.pop("_valid_to", None)
                out.append(
                    Obligation(
                        id=f"ob{counter:03d}",
                        kind=kind,
                        clause_section=clause.section,
                        source_quote=quote.strip(),
                        params=params,
                        valid_from=valid_from,
                        valid_to=valid_to,
                        confidence=Decimal(str(conf)),
                        note=f"extracted by {self.name} from {clause.citation()}",
                    )
                )
        return out

    # -- individual patterns ------------------------------------------------ #

    def _scan(self, clause: Clause) -> Iterator[tuple[ObligationKind, dict, str, str]]:
        """Run every pattern over one clause.

        All patterns read the clause *body*, never the heading. A heading is a
        title, and letting one into the match window produces confident
        nonsense: "Minimum Volume" reads as a volume commitment, and a
        rate-card item name grows backwards into the section title.
        """
        body_raw = clause.text
        if clause.heading and body_raw.startswith(clause.heading):
            body_raw = body_raw[len(clause.heading):]
        body = re.sub(r"\s+", " ", body_raw).strip()
        low = body.lower()

        # Item names are captured free-form, so these run on bounded spans.
        for segment in _segments(body_raw):
            yield from self._rate_caps(segment, low)
        yield from self._rate_card_rows(body_raw)

        # These need a wider window: a validity date or an index is routinely
        # stated in the sentence after the number it qualifies.
        yield from self._escalators(body, low)
        yield from self._surcharges(body, low)
        yield from self._rebates(body, low)
        yield from self._commitments(body, low)
        yield from self._sla(body, low)
        yield from self._payment_terms(body, low)
        yield from self._notice(body, low)
        yield from self._tax(body, low)
        yield from self._price_freeze(body, low)

    def _rate_caps(self, text: str, low: str) -> Iterator[tuple]:
        """Unit prices stated in prose, e.g. "X shall not exceed USD 240 per shipment"."""
        pat = re.compile(
            r"(?P<item>[A-Za-z][\w\s/&.'-]{2,60}?)\s*"
            r"(?:\((?P<sku>[A-Z0-9][A-Z0-9/-]{1,20})\)\s*)?"
            r"(?:shall\s+not\s+exceed|is\s+capped\s+at|capped\s+at|"
            r"shall\s+be\s+(?:billed|charged|invoiced)\s+at|"
            r"at\s+a\s+(?:rate|price)\s+of|priced\s+at)\s*"
            rf"{_CURRENCY}?\s*(?P<amount>[\d,]+(?:\.\d+)?)"
            r"\s*(?:per|/|each)\s*(?P<uom>[A-Za-z][\w]{0,15})",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            item = m.group("item").strip(" ,.;:-")
            item = re.sub(
                r"^(?:the|a|an|for|of|and|any|all|each)\s+", "", item, flags=re.I
            ).strip()
            if len(item) < 3:
                continue
            strong = bool(re.search(r"not\s+exceed|capped", m.group(0), re.I))
            params: dict[str, Any] = {
                "max_unit_price": str(_d(m.group("amount"))),
                "uom": m.group("uom"),
                "description_match": item,
            }
            if m.group("sku"):
                params["sku"] = m.group("sku")
            yield (
                ObligationKind.RATE_CAP,
                params,
                m.group(0),
                "0.9" if strong else "0.7",
            )
            yield from _basis_from_rate(params, m.group(0))

    _ROW_RE = re.compile(
        r"^\s*[-*\u2022]?\s*"
        r"(?P<item>[A-Za-z][^:|]{2,60}?)\s*"
        r"(?:\(\s*(?P<sku>[A-Z0-9][A-Z0-9/_-]{1,20})\s*\)\s*)?"
        r"[:\u2013-]\s*"
        rf"{_CURRENCY}?\s*(?P<amount>[\d,]+(?:\.\d+)?)\s*"
        r"(?:per|/|each)\s*(?P<uom>[A-Za-z][\w]{0,15})",
        re.IGNORECASE,
    )

    def _rate_card_rows(self, body_raw: str) -> Iterator[tuple]:
        """Read rate cards laid out as lists or tables.

        Real rate cards are rarely prose. They are bulleted lists
        ("Dry van linehaul (DVL-01): USD 1,100 per tonne") or pipe tables, and
        both carry the price without any "shall not exceed" wording. Both forms
        are read here at slightly lower confidence than an explicit cap clause,
        because a listed price is a rate, and whether it is also a ceiling is a
        question of the surrounding drafting.
        """
        lines = [ln for ln in body_raw.splitlines() if ln.strip()]

        pipe_rows = [ln for ln in lines if ln.strip().startswith("|")]
        if len(pipe_rows) >= 2:
            yield from self._pipe_table(pipe_rows)

        for ln in lines:
            if ln.strip().startswith("|"):
                continue
            m = self._ROW_RE.match(ln)
            if not m:
                continue
            item = m.group("item").strip(" ,.;:-\u2013")
            if len(item) < 3 or re.match(r"^[\d,.\s%]+$", item):
                continue
            params: dict[str, Any] = {
                "max_unit_price": str(_d(m.group("amount"))),
                "uom": m.group("uom"),
                "description_match": item,
            }
            if m.group("sku"):
                params["sku"] = m.group("sku")
            yield ObligationKind.RATE_CAP, params, ln.strip(), "0.8"
            yield from _basis_from_rate(params, ln.strip())

    @staticmethod
    def _pipe_table(rows: list[str]) -> Iterator[tuple]:
        """Parse a markdown-style rate table by reading its header names."""
        def cells(line: str) -> list[str]:
            return [c.strip() for c in line.strip().strip("|").split("|")]

        header = [h.lower() for h in cells(rows[0])]

        def find(*names: str) -> int | None:
            for i, h in enumerate(header):
                if any(n in h for n in names):
                    return i
            return None

        i_item = find("item", "service", "description", "lane", "product")
        i_rate = find("rate", "price", "amount", "cap", "cost")
        i_sku = find("sku", "code", "ref")
        i_uom = find("uom", "unit", "basis", "per")
        if i_item is None or i_rate is None:
            return

        for line in rows[1:]:
            c = cells(line)
            if not c or all(set(x) <= set("-: ") for x in c):
                continue  # separator row
            if max(i_item, i_rate) >= len(c):
                continue
            item = c[i_item].strip()
            amount = re.search(r"([\d,]+(?:\.\d+)?)", c[i_rate])
            if not item or not amount or len(item) < 3:
                continue
            params: dict[str, Any] = {
                "max_unit_price": str(_d(amount.group(1))),
                "description_match": item,
            }
            if i_uom is not None and i_uom < len(c) and c[i_uom]:
                params["uom"] = re.sub(r"^per\s+", "", c[i_uom], flags=re.I).strip()
            if i_sku is not None and i_sku < len(c) and c[i_sku]:
                params["sku"] = c[i_sku].strip()
            yield ObligationKind.RATE_CAP, params, line.strip(), "0.8"
            yield from _basis_from_rate(params, line.strip())

    def _escalators(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            r"(?:increase|escalat\w+|adjust\w+|uplift|revis\w+)(?:[^.;]|\.(?=\d)){0,120}?"
            r"(?:shall\s+not\s+exceed|not\s+exceed|capped\s+at|"
            r"maximum\s+of|no\s+more\s+than|limited\s+to)\s*"
            rf"{_PCT}",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            params: dict[str, Any] = {"max_pct": str(_d(m.group(1)))}
            # The index is often named just after the cap ("..., linked to CPI"),
            # so look at a window around the match rather than inside it.
            window = text[max(0, m.start() - 120): m.end() + 160]
            idx = re.search(r"\b(CPI|WPI|RPI|consumer price index)\b", window, re.I)
            if idx:
                params["index"] = idx.group(1).upper()
            if re.search(r"per\s+annum|annual|yearly", window, re.I):
                params["period"] = "annual"
            yield ObligationKind.ESCALATOR_CAP, params, m.group(0), "0.85"

    def _surcharges(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            r"(?P<name>[A-Za-z][\w\s-]{0,40}?surcharge|surcharge[\w\s-]{0,30}?)"
            r"(?:[^.;]|\.(?=\d)){0,120}?"
            r"(?:of|at|up\s+to|not\s+exceeding)\s*"
            rf"(?:(?P<pct>[\d]+(?:\.\d+)?)\s*(?:%|per\s*cent|percent)"
            rf"|{_CURRENCY}\s*(?P<flat>[\d,]+(?:\.\d+)?))",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            whole = m.group(0)
            name = m.group("name").strip(" ,.;:-")
            params: dict[str, Any] = {"description_match": name}
            code = re.search(r"\b(FUEL|PEAK|RESIDENTIAL|SECURITY|HANDLING|CONGESTION)\b",
                             whole, re.I)
            if code:
                params["code"] = code.group(1).upper()
            if m.group("pct"):
                params["max_pct_of_base"] = str(_d(m.group("pct")))
            elif m.group("flat"):
                params["max_amount"] = str(_d(m.group("flat")))

            params.update(self._window(text, m.start()))
            yield ObligationKind.SURCHARGE_ALLOWED, params, whole, "0.8"

    @staticmethod
    def _window(text: str, at: int) -> dict[str, Any]:
        """Find a validity window near a match.

        Every candidate is tried rather than just the first. "A fuel surcharge
        of up to 4% ... expires on 31 March 2026" contains an earlier "up to"
        that introduces a percentage, not a date; stopping at the first keyword
        loses the expiry and so lets a dead surcharge bill forever.
        """
        tail = text[at: at + 400]
        out: dict[str, Any] = {}

        end_pat = re.compile(
            r"(?:until|through|up\s+to|expir\w*\s+(?:on|at)|ceas\w*\s+on|"
            r"valid\s+(?:until|through|to)|no\s+later\s+than)\s+([^,.;)]{4,34})",
            re.IGNORECASE,
        )
        for m in end_pat.finditer(tail):
            d = parse_date(m.group(1))
            if d:
                out["_valid_to"] = d
                break

        start_pat = re.compile(
            r"(?:with\s+effect\s+from|effective\s+(?:from|on)|commencing(?:\s+on)?|"
            r"from)\s+([^,.;)]{4,34})",
            re.IGNORECASE,
        )
        for m in start_pat.finditer(tail):
            d = parse_date(m.group(1))
            if d:
                out["_valid_from"] = d
                break
        return out

    def _rebates(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            rf"rebate(?:[^.;]|\.(?=\d)){{0,60}}?of\s*{_PCT}(?:[^.;]|\.(?=\d)){{0,140}}?"
            rf"(?:exceed\w*|above|over|in\s+excess\s+of|greater\s+than)\s*"
            rf"{_CURRENCY}?\s*{_NUM}\s*(?P<unit>units?|tonnes?|kg|cases?|"
            rf"pieces?|litres?|liters?)?",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            params: dict[str, Any] = {"rebate_pct": str(_d(m.group(1)))}
            threshold = _d(m.group(2))
            if m.group("unit"):
                params["threshold_qty"] = str(threshold)
            else:
                params["threshold_amount"] = str(threshold)

            # Scope the rebate to what it is actually calculated on. Without this
            # a rebate on "linehaul volumes" silently accrues against every line
            # on the invoice, including accessorials in unrelated units.
            scope = re.search(
                r"on\s+(?:all\s+)?(?P<scope>[A-Za-z][\w\s-]{2,28}?)\s+"
                r"(?:volumes?|purchases?|quantities|spend|shipments?)",
                m.group(0),
                re.I,
            )
            if scope:
                params["description_match"] = scope.group("scope").strip()
            yield ObligationKind.VOLUME_REBATE, params, m.group(0), "0.85"

    def _commitments(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            rf"minimum\s+(?P<period>annual|monthly|quarterly)?\s*"
            rf"(?:spend|commitment|purchase|volume)(?:[^.;]|\.(?=\d)){{0,60}}?"
            rf"(?:of|totalling|not\s+less\s+than)\s*{_CURRENCY}\s*{_NUM}",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            params: dict[str, Any] = {"amount": str(_d(m.group(2)))}
            if m.group("period"):
                params["period"] = m.group("period").lower()
            yield ObligationKind.MIN_COMMITMENT, params, m.group(0), "0.8"

    def _sla(self, text: str, low: str) -> Iterator[tuple]:
        """Service targets and the credit a breach earns.

        Deliberately permitted to span sentences. Drafting almost always states
        the target in one sentence and the remedy in the next ("...at least 97%,
        measured monthly. Where the figure falls below, the Customer is entitled
        to a credit of 5%..."), and a sentence-bounded pattern finds neither.
        Scanning is already per-clause, so the span cannot wander into an
        unrelated term.
        """
        pat = re.compile(
            r"(?P<metric>uptime|availability|on-?time\s+delivery|fill\s+rate)"
            rf".{{0,80}}?(?:of\s+(?:at\s+least\s+)?|at\s+least\s+)?{_PCT}"
            rf".{{0,320}}?credit.{{0,100}}?{_PCT}",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            metric = re.sub(r"[\s-]+", "_", m.group("metric").strip().lower())
            metric = {
                "availability": "uptime_pct",
                "uptime": "uptime_pct",
                "on_time_delivery": "on_time_pct",
                "ontime_delivery": "on_time_pct",
                "fill_rate": "fill_rate_pct",
            }.get(metric, metric)
            yield (
                ObligationKind.SLA_CREDIT,
                {
                    "metric": metric,
                    "threshold": str(_d(m.group(2))),
                    "credit_pct": str(_d(m.group(3))),
                },
                m.group(0),
                "0.8",
            )

    def _payment_terms(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            rf"{_PCT}\s*(?:discount|deduction)(?:[^.;]|\.(?=\d)){{0,60}}?"
            rf"(?:paid|payment|settled)(?:[^.;]|\.(?=\d)){{0,40}}?within\s*{_NUM}\s*(?:calendar\s+)?days",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            yield (
                ObligationKind.PAYMENT_DISCOUNT,
                {"pct": str(_d(m.group(1))), "within_days": str(_d(m.group(2)))},
                m.group(0),
                "0.9",
            )
        # "2/10 net 30"
        for m in re.finditer(r"\b([\d.]+)\s*/\s*(\d+)\s*,?\s*net\s*(\d+)\b", text, re.I):
            yield (
                ObligationKind.PAYMENT_DISCOUNT,
                {"pct": m.group(1), "within_days": m.group(2), "net_days": m.group(3)},
                m.group(0),
                "0.9",
            )

    def _notice(self, text: str, low: str) -> Iterator[tuple]:
        """Notice periods, tagged with what the notice is actually for.

        A contract states several. "Thirty days' notice before a rate change"
        and "ninety days' notice before the term ends" look identical to a
        regex, and conflating them turns every price-review clause into a fake
        auto-renewal alarm. The purpose is read from the surrounding words, and
        the renewal rule consumes only renewal notices.
        """
        pat = re.compile(
            r"(?:not\s+less\s+than\s+)?(?P<num>[\w]+\s*\(\s*\d+\s*\)|\d+)\s*"
            r"(?:calendar\s+|business\s+)?days(?:\'|\u2019)?\s*"
            r"(?:prior\s+)?(?:written\s+)?notice",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            n = parse_number(m.group("num"))
            if n is None or n <= 0:
                continue
            window = text[max(0, m.start() - 200): m.end() + 200].lower()
            if re.search(
                r"renew|terminat|expir|end\s+of\s+the|then-current\s+term|"
                r"non-?renewal|cancel",
                window,
            ):
                purpose = "renewal"
            elif re.search(r"rate|price|charge|adjust|increase|escalat|tariff", window):
                purpose = "price_change"
            else:
                purpose = "unspecified"
            yield (
                ObligationKind.NOTICE_PERIOD,
                {"days": str(n), "purpose": purpose},
                m.group(0),
                "0.9" if purpose == "renewal" else "0.7",
            )

    def _tax(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            rf"\b(?:GST|VAT|IGST|CGST|SGST|sales\s+tax|service\s+tax)\b"
            rf"(?:[^.;]|\.(?=\d)){{0,50}}?(?:at|of|@)\s*{_PCT}",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            yield ObligationKind.TAX_RATE, {"expected_pct": str(_d(m.group(1)))}, m.group(0), "0.75"

    def _price_freeze(self, text: str, low: str) -> Iterator[tuple]:
        pat = re.compile(
            r"(?:prices?|rates?|charges?)(?:[^.;]|\.(?=\d)){0,60}?"
            r"(?:shall\s+remain\s+(?:firm|fixed|unchanged)|held\s+firm|"
            r"fixed|frozen|no\s+increase)(?:[^.;]|\.(?=\d)){0,80}?"
            r"(?:until|through|up\s+to)\s+([^,.;)]{4,30})",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            d = parse_date(m.group(1))
            if not d:
                continue
            yield (
                ObligationKind.PRICE_FREEZE,
                {"_valid_to": d, "until": d},
                m.group(0),
                "0.85",
            )


class LLMExtractor:
    """Adapter for reading messy contracts with a language model.

    ``complete`` is any callable taking a prompt and returning the model's text.
    Nothing here imports a vendor SDK, so the package stays dependency-free and
    the audit stays runnable offline with the pattern extractor.

    Output is validated against :class:`ObligationKind` and anything unparseable
    is dropped rather than guessed at. Confidence is capped below 1.0 because a
    model reading a contract is evidence, not proof.
    """

    name = "llm"
    MAX_CONFIDENCE = Decimal("0.85")

    PROMPT = """You are extracting machine-checkable billing obligations from a contract clause.

Return ONLY a JSON array. Each element:
  {{"kind": <one of {kinds}>,
   "params": {{...}},
   "source_quote": "<verbatim span from the clause>",
   "confidence": <0..1>}}

Rules:
- Use ONLY terms stated in the clause. Never infer a number that is not written.
- If the clause states no checkable billing term, return [].
- params by kind:
  rate_cap: max_unit_price, uom, description_match (and sku if given)
  escalator_cap: max_pct, index?, period?
  surcharge_allowed: code?, description_match, max_pct_of_base? or max_amount?
  volume_rebate: rebate_pct, threshold_qty? or threshold_amount?
  min_commitment: amount, period?
  sla_credit: metric, threshold, credit_pct
  payment_discount: pct, within_days
  notice_period: days
  uom_basis: description_match, uom, units_per?
  tax_rate: expected_pct
  price_freeze: until (YYYY-MM-DD)

Clause {section} ({heading}):
\"\"\"{text}\"\"\"
"""

    def __init__(self, complete: Callable[[str], str]) -> None:
        self.complete = complete

    def extract(self, clauses: list[Clause]) -> list[Obligation]:
        out: list[Obligation] = []
        counter = 0
        kinds = ", ".join(f'"{k.value}"' for k in ObligationKind)
        for clause in clauses:
            prompt = self.PROMPT.format(
                kinds=kinds,
                section=clause.section,
                heading=clause.heading,
                text=clause.text[:6000],
            )
            try:
                raw = self.complete(prompt)
                items = json.loads(_strip_fence(raw))
            except Exception:
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    kind = ObligationKind(str(item.get("kind", "")).strip())
                except ValueError:
                    continue
                params = item.get("params")
                if not isinstance(params, dict):
                    continue
                conf = Decimal(str(item.get("confidence", "0.7")))
                counter += 1
                out.append(
                    Obligation(
                        id=f"llm{counter:03d}",
                        kind=kind,
                        clause_section=clause.section,
                        source_quote=str(item.get("source_quote", ""))[:600],
                        params={k: v for k, v in params.items() if v is not None},
                        confidence=min(conf, self.MAX_CONFIDENCE),
                        note=f"extracted by {self.name}; review before disputing",
                    )
                )
        return out


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"```\s*$", "", text)
    return text.strip()


# --------------------------------------------------------------------------- #
# assembling a contract
# --------------------------------------------------------------------------- #

def build_contract(
    text: str,
    *,
    contract_id: str,
    counterparty: str,
    title: str = "",
    currency: str = "USD",
    effective_from: _dt.date | None = None,
    effective_to: _dt.date | None = None,
    auto_renews: bool = False,
    extractor: ObligationExtractor | None = None,
    source_path: str | None = None,
) -> Contract:
    """Parse contract text and attach extracted obligations."""
    clauses = parse_clauses(text)
    ex = extractor or PatternExtractor()
    obligations = ex.extract(clauses)

    if effective_to is None or effective_from is None:
        guessed_from, guessed_to = _guess_term(text)
        effective_from = effective_from or guessed_from
        effective_to = effective_to or guessed_to
    if not auto_renews:
        auto_renews = bool(
            re.search(r"automatically\s+renew|auto-?renew|shall\s+renew", text, re.I)
        )

    return Contract(
        id=contract_id,
        counterparty=counterparty,
        title=title,
        currency=currency,
        effective_from=effective_from,
        effective_to=effective_to,
        auto_renews=auto_renews,
        clauses=clauses,
        obligations=obligations,
        source_path=source_path,
    )


def _guess_term(text: str) -> tuple[_dt.date | None, _dt.date | None]:
    start = end = None
    m = re.search(r"(?:commenc\w+|effective|begins?)\s+(?:on\s+)?([^,.;)]{4,30})", text, re.I)
    if m:
        start = parse_date(m.group(1))
    m = re.search(
        r"(?:expir\w+|terminat\w+|ends?|through|until)\s+(?:on\s+)?([^,.;)]{4,30})", text, re.I
    )
    if m:
        end = parse_date(m.group(1))
    return start, end


class TermSheet:
    """Hand-authored obligations, for when nothing should be guessed.

    Accepts the same JSON shape the extractors emit, so a reviewer can export
    extracted obligations, correct them, and feed them back as ground truth.
    """

    name = "term_sheet"

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items

    @classmethod
    def from_json(cls, text: str) -> "TermSheet":
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("obligations", [])
        return cls(list(data))

    def extract(self, clauses: list[Clause]) -> list[Obligation]:
        out: list[Obligation] = []
        for i, item in enumerate(self.items, start=1):
            payload = dict(item)
            payload.setdefault("id", f"ts{i:03d}")
            payload.setdefault("source_quote", "")
            payload.setdefault("note", "authored term sheet")
            out.append(Obligation(**payload))
        return out
