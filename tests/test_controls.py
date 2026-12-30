import json
import shutil
from datetime import date
from decimal import Decimal

import pytest

from ap.config import DATA_DIR, load_config
from ap.controls import run_controls
from ap.extract import ExtractionResult, extract_document
from ap.reference import Reference
from ap.schemas import ExtractedInvoice, LineItem

CFG = load_config()


@pytest.fixture
def ref(tmp_path):
    """A fresh copy of the reference data for each test, so posting in one test never leaks into another."""
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR, data)
    return Reference(data)


def lines(*rows):
    return [LineItem(description=d, quantity=Decimal(str(q)) if q is not None else None,
                     unit_price=Decimal(str(u)) if u is not None else None,
                     amount=Decimal(str(a)), confidence=0.95) for d, q, u, a in rows]


PO412_LINES = (("M8 hex bolts, box of 100", 40, 85, 3400),
               ("Stainless washers, pack of 500", 12, 100, 1200),
               ("Thread-lock compound, 50 ml", 20, 80, 1600))


def invoice(**overrides) -> ExtractedInvoice:
    data = dict(
        vendor_name="Northwind Industrial Supplies LLC", invoice_number="NWI-90001",
        invoice_date=date(2026, 12, 10), po_number="PO-2026-0412", currency="USD",
        subtotal=Decimal("6200.00"), tax=Decimal("496.00"), total=Decimal("6696.00"),
        lines=lines(*PO412_LINES),
    )
    data.update(overrides)
    inv = ExtractedInvoice(**data)
    inv.confidence = {k: 0.98 for k in ("vendor_name", "invoice_number", "invoice_date", "po_number",
                                        "currency", "subtotal", "tax", "total")}
    inv.source = {k: "text" for k in inv.confidence}
    return inv


def decide(ref, inv, pages=None, sha256=""):
    result = ExtractionResult(invoice=inv, notes=[], pages=pages or [{"source": "text"}], text="", cfg=CFG)
    return run_controls(result, ref, CFG, sha256)


def codes(report, severity=None):
    return [f.code for f in report.findings if severity is None or f.severity == severity]


def stage(report, name):
    return next(s for s in report.stages if s.stage == name)


def post(ref, inv, report):
    """Simulate what the engine does on approval: write the invoice and its matched lines to the ledger."""
    header = {
        "invoice_number": inv.invoice_number, "vendor_id": ref.find_vendor(inv.vendor_name)["vendor_id"],
        "po_number": inv.po_number, "invoice_date": inv.invoice_date.isoformat(), "currency": inv.currency,
        "subtotal": str(inv.subtotal), "tax": str(inv.tax or 0), "total": str(inv.total),
        "file_sha256": f"test-{inv.invoice_number}", "batch_id": "TEST",
        "posted_at": "2026-12-20T09:00:00", "posted_by": "test",
    }
    rows = [{"invoice_number": inv.invoice_number, "po_number": inv.po_number,
             "po_line_no": str(m["po_line"]), "quantity": m["quantity"] or "", "amount": m["amount"]}
            for m in report.line_matches if m["status"] == "matched"]
    ref.post(header, rows)


# ---- approval ----------------------------------------------------------------

def test_clean_invoice_is_approved_with_every_line_matched(ref):
    report = decide(ref, invoice())
    assert report.decision == "APPROVE"
    assert report.headline.startswith("All controls passed")
    assert all(m["status"] == "matched" for m in report.line_matches)
    assert report.amounts["released"] == Decimal("6696.00")
    assert report.amounts["at_risk"] == Decimal("0.00")


def test_partial_invoice_against_a_larger_po_is_approved(ref):
    """The case from the brief: 2 pumps invoiced against a PO for 5, so 3,000 remains."""
    inv = invoice(vendor_name="ABC Industrial Supplies Inc.", invoice_number="INV-1042", po_number="PO-2026-0205",
                  subtotal=Decimal("2000.00"), tax=Decimal("0.00"), total=Decimal("2000.00"),
                  lines=lines(("Industrial pump IP-200", 2, 1000, 2000)))
    report = decide(ref, inv)
    assert report.decision == "APPROVE"
    assert report.balance["remaining_after"] == Decimal("3000.00")
    assert "PARTIAL_BILLING" in codes(report, "info")


# ---- rejections --------------------------------------------------------------

def test_duplicate_invoice_is_rejected_and_stops_the_run(ref):
    inv = invoice(invoice_number="NWI-88190", po_number="PO-2026-0301", subtotal=Decimal("4150.00"),
                  tax=Decimal("332.00"), total=Decimal("4482.00"), lines=lines(("Fasteners and hardware Q3 batch", 1, 4150, 4150)))
    report = decide(ref, inv)
    assert report.decision == "REJECT"
    assert "DUPLICATE_INVOICE" in codes(report, "reject")
    assert stage(report, "Duplicate check").status == "stopped"
    assert stage(report, "PO balance and tolerance").status == "skipped"
    assert "Not run" in stage(report, "PO balance and tolerance").summary


def test_the_same_file_posted_twice_is_rejected(ref):
    report = decide(ref, invoice(), sha256="seed")       # the seed ledger's file fingerprint
    assert "DUPLICATE_FILE" in codes(report, "reject")
    assert report.decision == "REJECT"


def test_cancelled_po_is_rejected(ref):
    ref.pos["PO-2026-0412"].status = "CANCELLED"
    report = decide(ref, invoice())
    assert report.decision == "REJECT"
    assert "PO_CANCELLED" in codes(report, "reject")


def test_invoice_quoting_another_vendors_po_is_rejected(ref):
    """An unknown company quoting a PO issued to Cobalt is a fraud signal, so this is a reject, not a hold."""
    inv = invoice(vendor_name="Ardent Consulting Group LLC", invoice_number="ARD-2041", po_number="PO-2026-0446",
                  subtotal=Decimal("2350.00"), tax=Decimal("0.00"), total=Decimal("2350.00"),
                  lines=lines(("HVAC preventive maintenance Building 2", 1, 2350, 2350)))
    report = decide(ref, inv)
    assert report.decision == "REJECT"
    assert "PO_VENDOR_MISMATCH" in codes(report, "reject")


# ---- holds -------------------------------------------------------------------

def test_unregistered_vendor_is_held_for_onboarding_not_rejected(ref):
    inv = invoice(vendor_name="Ardent Consulting Group LLC", invoice_number="ARD-2041", po_number=None,
                  subtotal=Decimal("3800.00"), tax=Decimal("0.00"), total=Decimal("3800.00"),
                  lines=lines(("Process benchmarking workshop", 1, 3800, 3800)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "VENDOR_UNREGISTERED" in codes(report, "hold")
    assert "reject" not in {f.severity for f in report.findings}
    assert "Line matching" in report.not_evaluated


def test_blocked_vendor_is_held(ref):
    inv = invoice(vendor_name="Pinecrest Software GmbH", invoice_number="PSG-77", po_number=None,
                  currency="EUR", subtotal=Decimal("1200.00"), tax=Decimal("0.00"), total=Decimal("1200.00"),
                  lines=lines(("Licence renewal", 1, 1200, 1200)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "VENDOR_BLOCKED" in codes(report, "hold")


def test_missing_po_suggests_the_likely_po_but_does_not_guess(ref):
    inv = invoice(vendor_name="Cobalt Facilities Services LLC", invoice_number="CFS-7790", po_number=None,
                  subtotal=Decimal("4644.00"), tax=Decimal("0.00"), total=Decimal("4644.00"),
                  lines=lines(("HVAC filter replacement, Level 2", 24, 96, 2304),
                              ("Quarterly preventive maintenance visit", 6, 390, 2340)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert report.candidates[0]["po_number"] == "PO-2026-0438"
    message = next(f.message for f in report.findings if f.code == "PO_MISSING")
    assert "PO-2026-0438" in message
    assert "Line matching" in report.not_evaluated          # nothing is matched until a person confirms the PO


def test_arithmetic_error_is_held_and_the_stated_total_not_trusted(ref):
    inv = invoice(vendor_name="Cobalt Facilities Services LLC", invoice_number="CFS-7710", po_number="PO-2026-0438",
                  subtotal=Decimal("4644.00"), tax=Decimal("0.00"), total=Decimal("4700.00"),
                  lines=lines(("HVAC filter replacement, Level 2", 24, 96, 2304),
                              ("Quarterly preventive maintenance visit", 6, 390, 2340)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "TOTAL_MISMATCH" in codes(report, "hold")
    assert report.amounts["released"] == Decimal("0.00")


def test_price_variance_beyond_tolerance_is_held(ref):
    inv = invoice(vendor_name="ABC Industrial Supplies Inc.", invoice_number="INV-1043", po_number="PO-2026-0205",
                  subtotal=Decimal("2080.00"), tax=Decimal("0.00"), total=Decimal("2080.00"),
                  lines=lines(("Industrial pump IP-200", 2, 1040, 2080)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "PRICE_VARIANCE" in codes(report, "hold")


def test_line_quantity_above_what_remains_on_the_po_is_held(ref):
    inv = invoice(invoice_number="NWI-90002", subtotal=Decimal("6500.00"), tax=Decimal("520.00"),
                  total=Decimal("7020.00"),
                  lines=lines(("M8 hex bolts, box of 100", 40, 85, 3400),
                              ("Stainless washers, pack of 500", 15, 100, 1500),
                              ("Thread-lock compound, 50 ml", 20, 80, 1600)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "LINE_OVER_QUANTITY" in codes(report, "hold")
    assert "OVER_BILLED" in codes(report, "hold")          # the header also exceeds the PO


def test_line_that_is_not_on_the_po_is_held(ref):
    inv = invoice(invoice_number="NWI-90004", subtotal=Decimal("500.00"), tax=Decimal("0.00"),
                  total=Decimal("500.00"), lines=lines(("Gift cards", 1, 500, 500)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "LINE_NOT_ON_PO" in codes(report, "hold")


def test_near_duplicate_with_a_new_number_is_held_not_rejected(ref):
    inv = invoice(invoice_number="NWI-90003", po_number="PO-2026-0301", invoice_date=date(2026, 10, 20),
                  subtotal=Decimal("4150.00"), tax=Decimal("332.00"), total=Decimal("4482.00"),
                  lines=lines(("Fasteners and hardware Q3 batch", 1, 4150, 4150)))
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "NEAR_DUPLICATE" in codes(report, "hold")
    assert "DUPLICATE_INVOICE" not in codes(report)


@pytest.mark.parametrize("invoice_date, code", [
    (date(2027, 1, 5), "FUTURE_DATED"),
    (date(2026, 5, 1), "STALE_INVOICE"),
])
def test_future_and_stale_invoices_are_held(ref, invoice_date, code):
    report = decide(ref, invoice(invoice_date=invoice_date))
    assert report.decision == "HOLD"
    assert code in codes(report, "hold")


def test_currency_mismatch_with_the_po_is_held(ref):
    report = decide(ref, invoice(currency="CAD"))
    assert report.decision == "HOLD"
    assert "CURRENCY_MISMATCH" in codes(report, "hold")


def test_uncertain_extraction_becomes_a_hold(ref):
    inv = invoice()
    inv.confidence["total"] = 0.70
    report = decide(ref, inv)
    assert report.decision == "HOLD"
    assert "LOW_CONFIDENCE" in codes(report, "hold")


# ---- OCR currency corroboration ----------------------------------------------

def test_ocr_currency_is_accepted_when_the_po_and_vendor_agree(ref):
    inv = invoice()
    inv.confidence["currency"] = 0.89
    inv.source["currency"] = "ocr"
    report = decide(ref, inv, pages=[{"source": "ocr"}])
    assert "CURRENCY_CORROBORATED" in codes(report, "info")
    assert "OCR_CONFIDENCE" not in codes(report)
    assert report.decision == "APPROVE"


def test_ocr_currency_is_not_accepted_without_corroboration(ref, monkeypatch):
    monkeypatch.setitem(CFG, "currency_corroboration", False)
    inv = invoice()
    inv.confidence["currency"] = 0.89
    inv.source["currency"] = "ocr"
    report = decide(ref, inv, pages=[{"source": "ocr"}])
    assert "OCR_CONFIDENCE" in codes(report, "hold")
    assert report.decision == "HOLD"


# ---- the split-billing chain across posted invoices ---------------------------

def test_split_billing_chain_approves_the_balance_then_holds_the_overrun(ref):
    """PO-2026-0455 is for 10,000 and already has 7,000 billed. The brief's pattern: a balance is
    approved, and the invoice that would exceed it is held."""
    part1 = invoice(vendor_name="Brightline Logistics Inc.", invoice_number="BLG-5531", po_number="PO-2026-0455",
                    invoice_date=date(2026, 12, 10), subtotal=Decimal("3000.00"), tax=Decimal("217.50"),
                    total=Decimal("3217.50"), lines=lines(("LTL freight Zone 3 shipments phase 1", None, None, 3000)))
    r1 = decide(ref, part1)
    assert r1.decision == "APPROVE"
    assert r1.balance["remaining_after"] == Decimal("0.00")
    post(ref, part1, r1)

    part2 = invoice(vendor_name="Brightline Logistics Inc.", invoice_number="BLG-5540", po_number="PO-2026-0455",
                    invoice_date=date(2026, 12, 18), subtotal=Decimal("4000.00"), tax=Decimal("290.00"),
                    total=Decimal("4290.00"), lines=lines(("LTL freight Zone 3 shipments phase 2", None, None, 4000)))
    r2 = decide(ref, part2)
    assert r2.decision == "HOLD"
    assert "LINE_OVER_AMOUNT" in codes(r2, "hold")
    assert "OVER_BILLED" in codes(r2, "hold")
    assert r2.balance["excess"] == Decimal("4000.00")


# ---- end to end from a real PDF ----------------------------------------------

def test_standard_pdf_invoice_is_approved_end_to_end(ref, fixtures):
    result = extract_document(fixtures / "std_northwind.pdf", CFG)
    report = run_controls(result, ref, CFG)
    assert report.decision == "APPROVE"


def test_missing_po_pdf_is_held_with_a_suggestion_end_to_end(ref, fixtures):
    result = extract_document(fixtures / "missing_po.pdf", CFG)
    report = run_controls(result, ref, CFG)
    assert report.decision == "HOLD"
    assert "PO_MISSING" in codes(report, "hold")
    assert report.candidates and report.candidates[0]["po_number"] == "PO-2026-0438"


def test_report_is_json_serialisable_for_the_audit_log(ref):
    report = decide(ref, invoice())
    data = report.to_dict()
    json.dumps(data)
    assert data["decision"] == "APPROVE"
    assert data["stages"][0]["stage"] == "Extraction"


def test_tax_inclusive_invoice_is_compared_net_of_tax(ref):
    """Regression: 3 desks at 540 including 8% VAT are 500 net each, which is exactly the PO price.
    Comparing the gross price made every correct tax-inclusive invoice look overpriced."""
    inv = invoice(vendor_name="Maple Office Solutions Ltd.", invoice_number="MOS-5501", po_number="PO-2026-0480",
                  subtotal=Decimal("1500.00"), tax=Decimal("120.00"), total=Decimal("1620.00"),
                  lines=lines(("Standing desk 1.2m", 3, 540, 1620)))
    inv.tax_included = True
    inv.tax_rate_pct = Decimal("8")
    report = decide(ref, inv)
    assert report.decision == "APPROVE", report.headline
    assert report.line_matches[0]["unit_price"] == "500.00"
    assert report.line_matches[0]["amount"] == "1500.00"        # netted, so it bills the PO correctly


def test_an_assumed_currency_is_accepted_when_po_and_vendor_agree(ref):
    """A currency the invoice does not state is assumed, then corroborated by the PO and the vendor master."""
    from ap.extract import Issue
    result = ExtractionResult(invoice=invoice(), notes=[Issue("currency", "CURRENCY_ASSUMED", "review",
                                                              "No currency stated")],
                              pages=[{"source": "text"}], text="", cfg=CFG)
    report = run_controls(result, ref, CFG)
    assert "CURRENCY_CORROBORATED" in codes(report, "info")
    assert "CURRENCY_ASSUMED" not in codes(report, "hold")
    assert report.decision == "APPROVE"
