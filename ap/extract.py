"""Field extraction: page text to a validated ExtractedInvoice.

Labelled values are read first ("Invoice No", "Total Due", "Date issued"). A value with the right shape
but no label is a fallback at lower confidence. Each field records its source and confidence, and every
doubt becomes an issue a reviewer can see. This module decides nothing about approval; that is the
control engine's job.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal

from ap.ocr import PageText, read_pages
from ap.reference import money
from ap.schemas import ExtractedInvoice, LineItem

# Confidence by how a value was found. Multiplied by the page's OCR confidence (1.0 for a text layer).
LABELLED = 0.98
PATTERN_ONLY = 0.75
TOP_LINE_VENDOR = 0.95
CURRENCY_SYMBOL = 0.93
DERIVED = 0.90
AMBIGUOUS_DATE = 0.60
ASSUMED = 0.50
LINE_4COL = 0.95
LINE_2COL = 0.90

LABEL = {
    "vendor_name": "Vendor name", "invoice_number": "Invoice number", "invoice_date": "Invoice date",
    "po_number": "PO number", "currency": "Currency", "subtotal": "Subtotal", "tax": "Tax",
    "total": "Total", "lines": "Line items",
}
SYMBOL_CURRENCY = {"$": "USD", "€": "EUR", "£": "GBP"}
GENERIC_TITLES = {"invoice", "tax invoice", "bill", "statement", "receipt", "credit note", "proforma invoice"}
NOT_VENDOR_START = ("bill to", "ship to", "invoice", "date", "due", "terms", "page", "po:", "po ",
                    "purchase order", "your po", "amount", "total", "subtotal")

AMT = r"-?\$?(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+\.\d{2})"
MONEY_TOKEN = re.compile(r"(?<![\w.,/\-])\$?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+\.\d{2}|\d{3,})(?![\w%/])")
RATE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%")
CURRENCY_CODE = re.compile(r"\b(USD|EUR|GBP|CAD|AUD|INR)\b")

VENDOR_LABEL = re.compile(r"^(?:from|vendor|supplier|seller|issued\s+by)\s*:\s*(.+)$", re.I)
INVOICE_LABEL = re.compile(
    r"(?:invoice\s*(?:no\.?|number|num\.?|#|id)|inv\.?\s*(?:no\.?|#)|bill\s*(?:no\.?|number)"
    r"|document\s*(?:no\.?|number))\s*[:#]?\s*([A-Z0-9][A-Z0-9/-]{2,})", re.I)
PO_LABEL = re.compile(
    r"(?:p\.?\s?o\.?\s*(?:no\.?|number|num\.?|#)|purchase\s+order(?:\s*(?:no\.?|number|#))?"
    r"|your\s+po|\bpo\s*:)\s*[:#]?\s*(PO[-\s]?\d[A-Z0-9-]*)", re.I)
PO_SHAPE = re.compile(r"\b(PO[-\s]?\d[A-Z0-9-]*)", re.I)
DATE_TOKEN = (r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}"
              r"|\d{1,2}\s+[A-Za-z]{3,9}\.?,?\s+\d{4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})")
DATE_LABEL = re.compile(
    r"(?:invoice\s*date|date\s*of\s*issue|date\s*issued|issue\s*date|invoice\s*dated|\bdated?\b)"
    r"\s*:?\s*" + DATE_TOKEN, re.I)
DATE_ANY = re.compile(DATE_TOKEN, re.I)
SUBTOTAL_LABEL = re.compile(
    r"\b(sub\s*total|net\s*amount|net\s*total|total\s*excl\w*|amount\s*excl\w*|before\s+tax)\b", re.I)
TOTAL_LABEL = re.compile(r"\b(total\s*due|amount\s*due|balance\s*due|grand\s*total|total)\b", re.I)
TAX_LABEL = re.compile(r"\b(sales\s*tax|vat|gst|tax)\b", re.I)
INCLUDED = [re.compile(p, re.I) for p in (
    r"prices?\s+(?:are\s+)?(?:including|includes?|included|inclusive\s+of)\s+(?:\d+(?:\.\d+)?\s*%\s*)?(?:tax|vat|gst)",
    r"(?:tax|vat|gst)\s+(?:is\s+)?(?:included|inclusive)",
    r"\bincl\.?\s+(?:\d+(?:\.\d+)?\s*%\s*)?(?:tax|vat|gst)\b",
    r"\bincluding\s+(?:\d+(?:\.\d+)?\s*%\s*)?(?:tax|vat|gst)\b",
)]
ITEM_4COL = re.compile(rf"^(?P<desc>.*[A-Za-z].*?)\s+(?P<qty>\d+(?:\.\d+)?)\s+(?P<unit>{AMT})\s+(?P<amt>{AMT})$")
ITEM_2COL = re.compile(rf"^(?P<desc>.*[A-Za-z].*?)\s+(?P<amt>{AMT})$")
NOT_ITEM = re.compile(
    r"\b(invoice|date|due|terms|bill\s*to|ship\s*to|po|purchase\s*order|your\s*po|vendor|tel|phone"
    r"|email|ein|iban|account|sort\s*code)\b", re.I)
HEADER_WORDS = re.compile(r"\b(description|item|service|particulars)\b", re.I)
HEADER_COLS = re.compile(r"\b(qty|quantity|price|rate|amount|unit)\b", re.I)
ITEM_END = re.compile(r"\b(sub\s*total|net\s*amount|net\s*total|total|amount\s*due|balance\s*due|tax|vat|gst)\b", re.I)
MONTH_FORMATS = ("%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y")


@dataclass
class Row:
    page: int
    page_conf: float
    source: str      # "text" or "ocr"
    text: str


@dataclass
class Hit:
    value: object
    row: Row
    base: float
    ambiguous: bool = False
    raw: str = ""

    @property
    def confidence(self) -> float:
        return round(self.base * self.row.page_conf, 3)


@dataclass
class Issue:
    field: str
    code: str
    severity: str    # hold | review | info
    message: str


@dataclass
class ExtractionResult:
    invoice: ExtractedInvoice
    notes: list[Issue]
    pages: list[dict]
    text: str
    cfg: dict
    llm: dict = field(default_factory=dict)

    def issues(self) -> list[Issue]:
        return self.notes + field_issues(self)


# ---- small helpers ---------------------------------------------------------

def _num(text: str) -> Decimal:
    return money(text.replace("$", "").replace(",", ""))


def _clean(text: str) -> str:
    return " ".join(text.strip().strip(":").split())


def _vendor_ok(text: str) -> bool:
    s = _clean(text)
    low = s.lower()
    if len(s) < 3 or low in GENERIC_TITLES or low.startswith(NOT_VENDOR_START):
        return False
    if ":" in s or "@" in s or "www." in low or s[0].isdigit():
        return False
    return re.search(r"[A-Za-z]{3}", s) is not None


def norm_po(text: str) -> str:
    """'PO 2026 0412' and 'po-2026-0412' both become 'PO-2026-0412'."""
    v = re.sub(r"\s+", "-", text.strip().upper())
    v = re.sub(r"^PO-?", "PO-", v)
    return v.strip("-")


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(raw: str, default_order: str) -> tuple[date | None, bool]:
    """Return (date, ambiguous). A dd/mm vs mm/dd date is ambiguous unless one part is over 12."""
    s = " ".join(raw.strip().split())
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        return _safe_date(int(m[1]), int(m[2]), int(m[3])), False
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", s)
    if m:
        a, b, year = int(m[1]), int(m[2]), int(m[3])
        if a > 12 >= b:                       # day first, unambiguous: 15-12-2026
            return _safe_date(year, b, a), False
        if b > 12 >= a or a == b:             # month first, unambiguous: 12/19/2026
            return _safe_date(year, a, b), False
        if default_order == "DMY":            # genuinely ambiguous: 03-04-2026
            return _safe_date(year, b, a), True
        return _safe_date(year, a, b), True
    cleaned = " ".join(re.sub(r"[.,]", " ", s).split())
    for fmt in MONTH_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date(), False
        except ValueError:
            continue
    return None, False


def _choose(name: str, hits: list[Hit], notes: list[Issue]) -> Hit | None:
    """Best hit: labelled first, then highest confidence, then earliest page. Conflicts halve confidence."""
    if not hits:
        return None
    best = sorted(hits, key=lambda h: (-h.confidence, h.row.page))[0]
    distinct = sorted({str(h.value) for h in hits})
    if len(distinct) > 1:
        notes.append(Issue(name, "CONFLICT", "review",
                           f"{LABEL[name]} reads differently across pages: {' / '.join(distinct)}."))
        best = replace(best, base=best.base * 0.5)
    return best


def _set(inv: ExtractedInvoice, name: str, hit: Hit, source: str | None = None,
         confidence: float | None = None) -> None:
    setattr(inv, name, hit.value)
    inv.confidence[name] = hit.confidence if confidence is None else confidence
    inv.source[name] = source or hit.row.source


def _is_total_line(t: str) -> bool:
    if re.search(r"sub\s*total|excl|before\s+tax|\bnet\b", t, re.I):
        return False
    if re.search(r"\b(tax|vat|gst)\b", t, re.I) and not re.search(r"incl", t, re.I):
        return False
    return True


def _is_tax_line(t: str) -> bool:
    return bool(TAX_LABEL.search(t)) and not re.search(r"incl|includ|sub\s*total|\bnet\b", t, re.I)


def _money_last(text: str) -> Decimal | None:
    found = MONEY_TOKEN.findall(text)
    return _num(found[-1]) if found else None


def _item(desc: str, qty: str | None, unit: str | None, amt: str, base: float, row: Row) -> LineItem:
    return LineItem(
        description=_clean(desc),
        quantity=Decimal(qty) if qty else None,
        unit_price=_num(unit) if unit else None,
        amount=_num(amt),
        confidence=round(base * row.page_conf, 3),
    )


def _line_items(rows: list[Row]) -> list[LineItem]:
    """Line items sit between the table header and the first subtotal/tax/total line."""
    start = 0
    for i, r in enumerate(rows):
        if HEADER_WORDS.search(r.text) and HEADER_COLS.search(r.text):
            start = i + 1
            break
    items: list[LineItem] = []
    for r in rows[start:]:
        t = r.text
        m4 = ITEM_4COL.match(t)
        if m4 and not NOT_ITEM.search(t):
            items.append(_item(m4["desc"], m4["qty"], m4["unit"], m4["amt"], LINE_4COL, r))
            continue
        if ITEM_END.search(t):
            if items:
                break
            continue          # e.g. 'Prices include tax' above the first item
        m2 = ITEM_2COL.match(t)
        if m2 and not NOT_ITEM.search(t):
            items.append(_item(m2["desc"], None, None, m2["amt"], LINE_2COL, r))
    return items


# ---- the extraction --------------------------------------------------------

def extract_pages(pages: list[PageText], cfg: dict) -> ExtractionResult:
    ex = cfg["extraction"]
    order = ex.get("date_order", "MDY")
    notes: list[Issue] = []
    page_info: list[dict] = []
    rows: list[Row] = []

    for p in pages:
        page_info.append({"number": p.number, "source": p.source, "confidence": round(p.confidence, 3),
                          "characters": len(p.text.strip()), "error": p.error})
        if p.source == "none":
            notes.append(Issue("page", "PAGE_UNREADABLE", "review",
                               f"Page {p.number} could not be read ({p.error}). Its content is missing."))
            continue
        if p.source == "ocr":
            notes.append(Issue("page", "OCR_PAGE", "info",
                               f"Page {p.number} was read by OCR at {p.confidence:.0%} word confidence."))
        for line in p.text.splitlines():
            text = " ".join(line.split())
            if text:
                rows.append(Row(p.number, p.confidence, p.source, text))

    full_text = "\n".join(r.text for r in rows)
    inv = ExtractedInvoice()
    if not rows:
        notes.append(Issue("document", "NO_TEXT", "hold", "No readable text on any page."))
        return ExtractionResult(inv, notes, page_info, "", cfg)

    # Vendor: a 'From:' style label, else the top line of the document.
    hits: list[Hit] = []
    for r in rows:
        m = VENDOR_LABEL.match(r.text)
        if m and _vendor_ok(m.group(1)):
            hits.append(Hit(_clean(m.group(1)), r, LABELLED))
    if not hits:
        for r in rows[:4]:
            if _vendor_ok(r.text):
                hits.append(Hit(_clean(r.text), r, TOP_LINE_VENDOR))
                break
    best = _choose("vendor_name", hits, notes)
    if best:
        _set(inv, "vendor_name", best)

    # Invoice number: labelled only (a bare code is too easy to mistake for a PO or a reference).
    hits = []
    for r in rows:
        for m in INVOICE_LABEL.finditer(r.text):
            value = m.group(1).upper()
            if any(c.isdigit() for c in value):
                hits.append(Hit(value, r, LABELLED))
    best = _choose("invoice_number", hits, notes)
    if best:
        _set(inv, "invoice_number", best)

    # PO reference: labelled first; a bare PO-shaped code is a lower-confidence fallback.
    hits = []
    for r in rows:
        m = PO_LABEL.search(r.text)
        if m:
            hits.append(Hit(norm_po(m.group(1)), r, LABELLED))
    if not hits:
        for r in rows:
            m = PO_SHAPE.search(r.text)
            if m:
                hits.append(Hit(norm_po(m.group(1)), r, PATTERN_ONLY))
                break
    best = _choose("po_number", hits, notes)
    if best:
        _set(inv, "po_number", best)

    # Currency: a code, or a symbol at a lower confidence. Assumed (and flagged) if neither appears.
    hits = []
    for r in rows:
        m = CURRENCY_CODE.search(r.text)
        if m:
            hits.append(Hit(m.group(1), r, LABELLED))
        for symbol, code in SYMBOL_CURRENCY.items():
            if symbol in r.text:
                hits.append(Hit(code, r, CURRENCY_SYMBOL))
    best = _choose("currency", hits, notes)
    if best:
        _set(inv, "currency", best)
    else:
        inv.currency = cfg["base_currency"]
        inv.confidence["currency"] = ASSUMED
        inv.source["currency"] = "derived"
        notes.append(Issue("currency", "CURRENCY_ASSUMED", "review",
                           f"No currency stated, so {cfg['base_currency']} is assumed. Confirm before release."))

    # Invoice date: labelled first. Due dates are excluded. Ambiguous day/month order is flagged.
    hits = []
    for r in rows:
        if re.search(r"\bdue\b", r.text, re.I):
            continue
        m = DATE_LABEL.search(r.text)
        if m:
            value, amb = parse_date(m.group(1), order)
            if value:
                hits.append(Hit(value, r, AMBIGUOUS_DATE if amb else LABELLED, amb, m.group(1)))
    if not hits:
        for r in rows[:14]:
            if re.search(r"\b(due|terms|valid|expir\w*)\b", r.text, re.I):
                continue
            m = DATE_ANY.search(r.text)
            if m:
                value, amb = parse_date(m.group(1), order)
                if value:
                    hits.append(Hit(value, r, AMBIGUOUS_DATE if amb else PATTERN_ONLY, amb, m.group(1)))
                    break
    best = _choose("invoice_date", hits, notes)
    if best:
        _set(inv, "invoice_date", best)
        if best.ambiguous:
            notes.append(Issue("invoice_date", "AMBIGUOUS_DATE", "review",
                               f"Invoice date '{best.raw}' could be read two ways. It was read as "
                               f"{best.value:%d %b %Y} using {order} order. Confirm the date."))

    # Amounts: subtotal, tax and total are read from labelled lines only.
    def amounts(label: re.Pattern, predicate) -> list[Hit]:
        out = []
        for r in rows:
            if label.search(r.text) and predicate(r.text):
                value = _money_last(r.text)
                if value is not None:
                    out.append(Hit(value, r, LABELLED))
        return out

    best = _choose("subtotal", amounts(SUBTOTAL_LABEL, lambda t: True), notes)
    if best:
        _set(inv, "subtotal", best)

    tax_rows = [r for r in rows if TAX_LABEL.search(r.text) and _is_tax_line(r.text)]
    best = _choose("tax", amounts(TAX_LABEL, _is_tax_line), notes)
    included_rows = [r for r in rows if any(p.search(r.text) for p in INCLUDED)]
    inv.tax_included = bool(included_rows)
    rate: Decimal | None = None
    for r in included_rows + tax_rows:
        m = RATE.search(r.text)
        if m:
            rate = Decimal(m.group(1))
            break
    if rate is not None:
        inv.tax_rate_pct = rate
    if best:
        _set(inv, "tax", best)
    elif not inv.tax_included:
        inv.tax = Decimal("0.00")
        inv.confidence["tax"] = DERIVED
        inv.source["tax"] = "derived"
        notes.append(Issue("tax", "NO_TAX_LINE", "info",
                           "No tax line found, so tax is treated as zero. The arithmetic check tests this."))

    best = _choose("total", amounts(TOTAL_LABEL, _is_total_line), notes)
    if best:
        _set(inv, "total", best)

    # Line items.
    inv.lines = _line_items(rows)

    # A printed "Subtotal" that equals a tax-inclusive total is the gross figure, not the net.
    if inv.tax_included and inv.subtotal is not None and inv.total is not None and inv.subtotal == inv.total:
        notes.append(Issue("subtotal", "SUBTOTAL_IS_GROSS", "info",
                           f"The printed subtotal {inv.subtotal} equals the tax-inclusive total, so it is "
                           "treated as gross and the net is derived from the stated rate."))
        inv.subtotal = None
        inv.confidence.pop("subtotal", None)
        inv.source.pop("subtotal", None)

    # Tax-included totals: split net and tax from the stated rate. Derived, and shown as derived.
    if inv.tax_included and inv.total is not None and inv.subtotal is None:
        if inv.tax is not None:
            inv.subtotal = money(inv.total - inv.tax)
            inv.confidence["subtotal"] = DERIVED
            inv.source["subtotal"] = "derived"
        elif rate:
            net = money(inv.total / (1 + rate / 100))
            inv.subtotal = net
            inv.confidence["subtotal"] = DERIVED
            inv.source["subtotal"] = "derived"
            inv.tax = money(inv.total - net)
            inv.confidence["tax"] = DERIVED
            inv.source["tax"] = "derived"
            notes.append(Issue("subtotal", "TAX_INCLUDED", "info",
                               f"The total includes {rate}% tax. Net {net} and tax {inv.tax} were derived from it."))
        else:
            notes.append(Issue("subtotal", "TAX_RATE_UNKNOWN", "review",
                               "The total includes tax, but the rate is not stated, so the net and tax "
                               "cannot be split. Confirm the rate."))

    return ExtractionResult(inv, notes, page_info, full_text, cfg)


def field_issues(res: ExtractionResult) -> list[Issue]:
    """Issues derived from the current field state: missing, low-confidence, OCR-gated, no lines."""
    if any(n.code in {"UNREADABLE_FILE", "NO_TEXT"} for n in res.notes):
        return []             # the document-level hold already explains everything
    ex = res.cfg["extraction"]
    floor = ex["min_field_confidence"]
    ocr_min = ex["ocr_auto_approve_min_confidence"]
    inv = res.invoice
    covered = {n.field for n in res.notes if n.code in {"AMBIGUOUS_DATE", "CURRENCY_ASSUMED"}}
    out: list[Issue] = []

    for name in res.cfg["required_fields"]:
        if getattr(inv, name) is None:
            if name == "subtotal" and inv.tax_included:
                continue      # covered by the TAX_RATE_UNKNOWN note
            out.append(Issue(name, "MISSING", "hold", f"{LABEL[name]} was not found on the invoice."))

    for name, c in inv.confidence.items():
        src = inv.source.get(name)
        if src == "llm" or name in covered:
            continue          # LLM fills carry their own LLM_FILLED note
        if c < floor:
            out.append(Issue(name, "LOW_CONFIDENCE", "review",
                             f"{LABEL[name]} was read with {c:.0%} confidence (floor {floor:.0%}). "
                             "Verify it against the document."))
        elif src == "ocr" and c < ocr_min:
            out.append(Issue(name, "OCR_CONFIDENCE", "review",
                             f"{LABEL[name]} was read by OCR at {c:.0%}, below the {ocr_min:.0%} needed "
                             "for automatic approval."))

    if not inv.lines:
        out.append(Issue("lines", "NO_LINE_ITEMS", "info",
                         "No line items could be read, so only header totals are available."))
    return out


def extract_document(path, cfg: dict, use_llm: bool = False, call_model=None) -> ExtractionResult:
    """Read a PDF end to end. The LLM step is optional and only fills gaps it can prove from the text."""
    try:
        pages = read_pages(path, ocr_enabled=cfg["extraction"]["ocr_enabled"])
    except Exception as exc:   # corrupt or unsupported file: a routed hold, not a crash
        empty = ExtractionResult(ExtractedInvoice(), [
            Issue("document", "UNREADABLE_FILE", "hold",
                  f"The file could not be opened as a PDF ({str(exc)[:120]}).")], [], "", cfg)
        return empty
    result = extract_pages(pages, cfg)
    if use_llm:
        from ap import llm   # imported here so the rules path has no LLM dependency
        caller = call_model or llm.anthropic_caller(cfg["llm"]["model"])
        result.llm = llm.fill_from_llm(result, caller)
    return result
