from datetime import date
from decimal import Decimal

import pytest

from ap.config import ROOT, load_config
from ap.extract import extract_document, parse_date
from ap.llm import grounded_number, parse_model_reply
from ap.ocr import tesseract_available
from ap.schemas import ExtractedInvoice

CFG = load_config()
needs_tesseract = pytest.mark.skipif(not tesseract_available(), reason="Tesseract is not installed")


def run(fixtures, name, **kwargs):
    return extract_document(fixtures / name, CFG, **kwargs)


def blocking(result):
    return [i for i in result.issues() if i.severity in ("hold", "review")]


def by_code(result):
    return {i.code: i for i in result.issues()}


# ---- layouts and label variants --------------------------------------------

def test_standard_layout_reads_every_field(fixtures):
    r = run(fixtures, "std_northwind.pdf")
    inv = r.invoice
    assert inv.vendor_name == "Northwind Industrial Supplies LLC"
    assert inv.invoice_number == "NWI-88213"
    assert inv.invoice_date == date(2026, 12, 15)
    assert inv.po_number == "PO-2026-0412"
    assert inv.currency == "USD"
    assert (inv.subtotal, inv.tax, inv.total) == (Decimal("6200.00"), Decimal("496.00"), Decimal("6696.00"))
    assert len(inv.lines) == 3
    assert inv.lines[0].quantity == 40 and inv.lines[0].amount == Decimal("3400.00")
    assert blocking(r) == []


def test_label_variants_and_formats_are_understood(fixtures):
    r = run(fixtures, "label_variants.pdf")
    inv = r.invoice
    assert inv.vendor_name == "ABC Industrial Supplies Inc."
    assert inv.invoice_number == "INV-1042"          # 'Document No' label
    assert inv.invoice_date == date(2026, 12, 2)     # 'Date issued' label, written-out month
    assert inv.po_number == "PO-205"                 # 'Your PO' label
    assert (inv.subtotal, inv.tax, inv.total) == (Decimal("2150.00"), Decimal("172.00"), Decimal("2322.00"))
    assert blocking(r) == []


def test_tax_included_total_is_split_and_marked_derived(fixtures):
    r = run(fixtures, "tax_included.pdf")
    inv = r.invoice
    assert inv.tax_included is True
    assert inv.tax_rate_pct == Decimal("8")
    assert inv.total == Decimal("5400.00")
    assert inv.subtotal == Decimal("5000.00")
    assert inv.tax == Decimal("400.00")
    assert inv.source["subtotal"] == "derived" and inv.source["tax"] == "derived"
    assert sum(line.amount for line in inv.lines) == Decimal("5400.00")
    assert blocking(r) == []


def test_ambiguous_date_is_flagged_not_silently_guessed(fixtures):
    r = run(fixtures, "ambiguous_date.pdf")
    assert r.invoice.invoice_date == date(2026, 3, 4)          # read with the configured MDY order
    assert "AMBIGUOUS_DATE" in by_code(r)
    assert by_code(r)["AMBIGUOUS_DATE"].severity == "review"


def test_missing_po_reference_is_a_hold(fixtures):
    r = run(fixtures, "missing_po.pdf")
    assert r.invoice.po_number is None
    missing = by_code(r)["MISSING"]
    assert missing.field == "po_number" and missing.severity == "hold"
    assert r.invoice.invoice_date == date(2026, 12, 19)        # 12/19/2026 is unambiguous


def test_multi_page_text_reads_every_page(fixtures):
    r = run(fixtures, "two_page_text.pdf")
    assert [p["source"] for p in r.pages] == ["text", "text"]
    assert r.invoice.invoice_number == "BLG-5600"
    assert len(r.invoice.lines) == 3                           # two on page 1, one on page 2
    assert (r.invoice.subtotal, r.invoice.tax, r.invoice.total) == (
        Decimal("7650.00"), Decimal("554.63"), Decimal("8204.63"))
    assert "CONFLICT" not in by_code(r)
    assert blocking(r) == []


@needs_tesseract
def test_scanned_two_page_invoice_is_read_page_by_page(fixtures):
    r = run(fixtures, "scan_two_page.pdf")
    assert [p["source"] for p in r.pages] == ["ocr", "ocr"]    # both pages, not just the first
    inv = r.invoice
    assert inv.invoice_number == "NWI-88214"
    assert inv.po_number == "PO-2026-0418"
    assert len(inv.lines) == 2
    assert inv.total == Decimal("3240.00")
    assert "CONFLICT" not in by_code(r)
    assert all(v > 0 for v in inv.confidence.values())         # every field carries a confidence
    # Policy: a currency symbol read by OCR below 90% is held for a person, not auto-approved.
    gated = [i for i in blocking(r) if i.code == "OCR_CONFIDENCE"]
    assert [i.field for i in gated] == ["currency"]


# ---- dates -------------------------------------------------------------------

@pytest.mark.parametrize("raw, order, expected, ambiguous", [
    ("15-12-2026", "MDY", date(2026, 12, 15), False),
    ("12/19/2026", "MDY", date(2026, 12, 19), False),
    ("03-04-2026", "MDY", date(2026, 3, 4), True),
    ("03-04-2026", "DMY", date(2026, 4, 3), True),
    ("2026-12-02", "MDY", date(2026, 12, 2), False),
    ("02 Dec 2026", "MDY", date(2026, 12, 2), False),
    ("Dec 2, 2026", "MDY", date(2026, 12, 2), False),
])
def test_date_parsing(raw, order, expected, ambiguous):
    assert parse_date(raw, order) == (expected, ambiguous)


# ---- the optional LLM step ----------------------------------------------------

def test_grounding_rejects_numbers_that_are_not_on_the_page():
    text = "Total Due $6,696.00 and a reference 15,000.00"
    assert grounded_number(Decimal("6696"), text)
    assert not grounded_number(Decimal("6697"), text)
    assert not grounded_number(Decimal("5000"), text)          # '15,000.00' is not '5,000'


def test_llm_fills_only_what_it_can_prove_from_the_page(fixtures):
    reply = ('{"invoice_number": "CFS-7790", "po_number": "PO-2026-0438", '
             '"invoice_date": "12/19/2026", "subtotal": 960, "total": 960}')
    r = run(fixtures, "llm_gap.pdf", use_llm=True, call_model=lambda system, user: reply)
    assert r.llm["status"] == "ok"
    assert r.invoice.invoice_number == "CFS-7790"              # present on the page: accepted
    assert r.invoice.source["invoice_number"] == "llm"
    assert r.invoice.po_number is None                         # not on the page: rejected
    assert any(x["field"] == "po_number" for x in r.llm["rejected"])
    assert "invoice_date" not in r.llm["filled"]               # rules already read it: left alone
    codes = by_code(r)
    assert codes["LLM_FILLED"].severity == "review"            # AI-filled fields always go to review
    assert "MISSING" in codes and codes["MISSING"].field == "po_number"


def test_llm_unavailable_degrades_gracefully(fixtures, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    r = run(fixtures, "llm_gap.pdf", use_llm=True)
    assert r.llm["status"] == "unavailable"
    assert r.invoice.invoice_number is None
    assert "MISSING" in by_code(r)


def test_corrupt_file_is_a_routed_hold_not_a_crash(tmp_path):
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"this is not a pdf")
    r = extract_document(bad, CFG)
    assert [i.code for i in r.issues()] == ["UNREADABLE_FILE"]
    assert r.issues()[0].severity == "hold"


def test_unparseable_model_reply_is_ignored(fixtures):
    r = run(fixtures, "llm_gap.pdf", use_llm=True, call_model=lambda system, user: "Sorry, I cannot help.")
    assert r.llm["status"] == "bad reply"
    assert r.invoice.invoice_number is None


def test_fenced_json_reply_is_accepted():
    parsed = parse_model_reply('```json\n{"invoice_number": "X-1", "total": 10.5}\n```')
    assert parsed.invoice_number == "X-1" and parsed.total == Decimal("10.5")


# ---- schema ----------------------------------------------------------------------

def test_extracted_output_passes_the_schema(fixtures):
    r = run(fixtures, "std_northwind.pdf")
    ExtractedInvoice.model_validate(r.invoice.model_dump())


def test_a_subtotal_printed_as_the_gross_total_is_treated_as_gross(tmp_path):
    from make_fixtures import write_text_pdf
    path = tmp_path / "gross.pdf"
    write_text_pdf(path, [["Maple Office Solutions Ltd.", "Invoice No: MOS-7001", "Invoice Date: 2026-12-10",
                           "Prices include 8% VAT", "Description Qty Unit price Amount",
                           "Standing desk 1.2m 3 540.00 1,620.00", "Subtotal $1,620.00",
                           "Total (incl. 8% tax) $1,620.00"]])
    r = extract_document(path, CFG)
    assert r.invoice.subtotal == Decimal("1500.00")       # net, derived from the rate
    assert r.invoice.tax == Decimal("120.00")
    assert "SUBTOTAL_IS_GROSS" in by_code(r)


@needs_tesseract
def test_a_degraded_scan_is_gated_to_a_clerk_not_auto_approved(tmp_path):
    """The OCR confidence gate must actually bite: a blurred copy of the good scan drops below the gate."""
    from PIL import ImageFilter
    import pdfplumber
    src = ROOT / "samples" / "INV-007_summit_scanned.pdf"
    with pdfplumber.open(str(src)) as pdf:
        img = pdf.pages[0].to_image(resolution=150).original.convert("L")
    out = tmp_path / "blurred.pdf"
    img.filter(ImageFilter.GaussianBlur(2.0)).convert("RGB").save(out, "PDF", resolution=150.0)
    r = extract_document(out, CFG)
    gated = [i.field for i in blocking(r) if i.code == "OCR_CONFIDENCE"]
    assert gated, "a blurred scan should have at least one field below the 90% gate"
    assert r.pages[0]["confidence"] < 0.95
