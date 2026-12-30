import json
import shutil
from decimal import Decimal

import pytest

from ap.config import ROOT, load_config
from ap.engine import Engine, ReviewError
from make_fixtures import write_text_pdf

CFG = load_config()


@pytest.fixture
def eng(tmp_path):
    """An isolated project: its own copy of the reference data, ledger and audit log."""
    root = tmp_path / "project"
    shutil.copytree(ROOT / "data", root / "data")
    shutil.copytree(ROOT / "config", root / "config")
    return Engine(root=root, cfg=CFG)


def pdf(path, lines):
    write_text_pdf(path, [lines])
    return path


def northwind_0418(path, number="NWI-88303", date_text="11-12-2026"):
    lines = ["Northwind Industrial Supplies LLC", "INVOICE"]
    if number:
        lines.append(f"Invoice No: {number}")
    lines += [f"Invoice Date: {date_text}", "PO Number: PO-2026-0418",
              "Description Qty Unit price Amount",
              "Thread-lock compound, 50 ml 25 80.00 2,000.00",
              "Stainless washers, pack of 500 10 100.00 1,000.00",
              "Subtotal $3,000.00", "Sales tax (8%) $240.00", "Total Due $3,240.00"]
    return pdf(path, lines)


def brightline(path, number, date_text, phase, amount, tax, total):
    return pdf(path, ["Brightline Logistics Inc.", f"Invoice No: {number}", f"Invoice Date: {date_text}",
                      "PO Number: PO-2026-0455", "Description Amount",
                      f"LTL freight Zone 3 shipments phase {phase} {amount}",
                      f"Subtotal ${amount}", f"Sales tax (7.25%) ${tax}", f"Total Due ${total}"])


def item(eng, item_id):
    return next(i for i in eng.items() if i.id == item_id)


def events(eng, action=None):
    rows = eng.audit.read()
    return [e for e in rows if action is None or e["event"] == action]


# ---- batch processing --------------------------------------------------------

def test_batch_is_decided_in_invoice_date_order_not_upload_order(eng, tmp_path, fixtures):
    part1 = brightline(tmp_path / "p1.pdf", "BLG-5531", "10 Dec 2026", 1, "3,000.00", "217.50", "3,217.50")
    part2 = brightline(tmp_path / "p2.pdf", "BLG-5540", "18 Dec 2026", 2, "4,000.00", "290.00", "4,290.00")
    # Batch 1 posts part 1 so the seeded PO has 10,000 billed. Batch 2 uploads part 2 *first*.
    b1 = eng.ingest([part1])
    list(eng.process(b1))
    b2 = eng.ingest([part2, fixtures / "std_northwind.pdf"])
    order = [e["file"] for e in (ev for ev in eng.process(b2) if ev["event"] == "decided")]
    assert order == ["std_northwind.pdf", "p2.pdf"]        # dated 15 Dec sorts before 18 Dec, though uploaded second
    assert item(eng, f"{b2}-001").status == "hold"
    assert item(eng, f"{b2}-001").report["balance"]["cumulative"] == "14000.00"


def test_the_same_file_twice_in_one_batch_posts_once(eng, fixtures):
    copy = fixtures / "std_northwind.pdf"
    bid = eng.ingest([copy, copy])
    list(eng.process(bid))
    statuses = [i.status for i in eng.items(bid)]
    assert statuses == ["posted", "rejected"]
    assert "DUPLICATE_FILE" in [f["code"] for f in item(eng, f"{bid}-002").report["findings"]]


def test_rerunning_a_batch_does_not_repost(eng, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf"])
    list(eng.process(bid))
    before = len(eng.ref.ledger)
    assert list(eng.process(bid)) == []                    # nothing is queued any more
    assert len(eng.ref.ledger) == before


def test_an_unreadable_file_is_held_and_the_rest_of_the_batch_continues(eng, tmp_path, fixtures):
    bad = tmp_path / "scan_garbage.pdf"
    bad.write_bytes(b"not a pdf at all")
    bid = eng.ingest([bad, fixtures / "std_northwind.pdf"])
    list(eng.process(bid))
    assert item(eng, f"{bid}-001").status == "hold"
    assert "UNREADABLE_FILE" in [f["code"] for f in item(eng, f"{bid}-001").report["findings"]]
    assert item(eng, f"{bid}-002").status == "posted"


# ---- reviewer actions and the policy -------------------------------------------

def test_clerk_can_approve_a_date_ambiguity_with_a_reason(eng, tmp_path):
    bid = eng.ingest([northwind_0418(tmp_path / "amb.pdf")])
    list(eng.process(bid))
    iid = f"{bid}-001"
    assert item(eng, iid).status == "hold"
    result = eng.review(iid, "approve_exception", actor="ana", role="ap_clerk",
                        reason="Confirmed the date with the vendor: 12 November 2026.")
    assert result["status"] == "posted"
    posted = item(eng, iid).posted
    assert posted["override"]["codes"] == ["AMBIGUOUS_DATE"]
    assert posted["override"]["reason"].startswith("Confirmed the date")
    assert eng.ref.billed_amount("PO-2026-0418") == Decimal("3000.00")


def test_clerk_cannot_approve_an_overrun_but_a_manager_can(eng, tmp_path):
    b1 = eng.ingest([brightline(tmp_path / "p1.pdf", "BLG-5531", "10 Dec 2026", 1, "3,000.00", "217.50", "3,217.50")])
    list(eng.process(b1))
    b2 = eng.ingest([brightline(tmp_path / "p2.pdf", "BLG-5540", "18 Dec 2026", 2, "4,000.00", "290.00", "4,290.00")])
    list(eng.process(b2))
    iid = f"{b2}-001"
    assert item(eng, iid).status == "hold"

    with pytest.raises(ReviewError, match="ap clerk cannot approve"):
        eng.review(iid, "approve_exception", actor="ana", role="ap_clerk", reason="Looks fine to me")
    assert any(e["event"] == "review_refused" and e["item_id"] == iid for e in eng.audit.read())
    assert item(eng, iid).status == "hold"

    eng.review(iid, "approve_exception", actor="mo", role="ap_manager",
               reason="Vendor confirmed a 4,000 price increase on the final phase; PO amendment raised.")
    assert item(eng, iid).status == "posted"
    assert eng.ref.billed_amount("PO-2026-0455") == Decimal("14000.00")


def test_an_arithmetic_error_cannot_be_approved_only_corrected(eng, tmp_path):
    bad = pdf(tmp_path / "cfs.pdf", ["Cobalt Facilities Services LLC", "Invoice No: CFS-7710",
                                     "Invoice Date: 12/19/2026", "PO Number: PO-2026-0438",
                                     "Description Qty Rate Amount",
                                     "HVAC filter replacement, Level 2 24 96.00 2,304.00",
                                     "Quarterly preventive maintenance visit 6 390.00 2,340.00",
                                     "Subtotal $4,644.00", "Sales tax (exempt) $0.00", "Total $4,700.00"])
    bid = eng.ingest([bad])
    list(eng.process(bid))
    iid = f"{bid}-001"
    assert "TOTAL_MISMATCH" in [f["code"] for f in item(eng, iid).report["findings"]]

    with pytest.raises(ReviewError, match="TOTAL_MISMATCH"):
        eng.review(iid, "approve_exception", actor="mo", role="ap_manager", reason="Pay the stated total")
    assert item(eng, iid).status == "hold"

    result = eng.review(iid, "correct_field", actor="ana", role="ap_clerk",
                        reason="Vendor's corrected total is 4,644.00 per their email.",
                        field="total", value="4644.00")
    assert result["status"] == "posted"
    corrections = [e for e in events(eng, "reviewer_action") if e.get("payload", {}).get("field") == "total"]
    assert corrections[0]["payload"]["before"] == "4700.00"
    assert corrections[0]["payload"]["after"] == "4644.00"


def test_a_correction_re_runs_the_controls_and_can_approve(eng, tmp_path):
    bid = eng.ingest([northwind_0418(tmp_path / "noinv.pdf", number=None, date_text="2026-12-04")])
    list(eng.process(bid))
    iid = f"{bid}-001"
    assert "MISSING" in [f["code"] for f in item(eng, iid).report["findings"]]

    result = eng.review(iid, "correct_field", actor="ana", role="ap_clerk",
                        reason="Invoice number read from the top of page 2.",
                        field="invoice_number", value="nwi-88302")
    assert result["decision"] == "APPROVE"
    assert item(eng, iid).status == "posted"
    assert item(eng, iid).posted["via"] == "review"
    assert eng.ref.ledger[-1]["invoice_number"] == "NWI-88302"


def test_confirming_a_candidate_po_re_runs_the_match(eng, fixtures):
    bid = eng.ingest([fixtures / "missing_po.pdf"])
    list(eng.process(bid))
    iid = f"{bid}-001"
    assert item(eng, iid).status == "hold"
    result = eng.review(iid, "confirm_po", actor="ana", role="ap_clerk",
                        reason="Requester confirmed PO-2026-0438 by email.", value="PO-2026-0438")
    assert result["decision"] == "APPROVE"
    assert item(eng, iid).extraction["invoice"]["po_number"] == "PO-2026-0438"
    assert eng.ref.billed_amount("PO-2026-0438") == Decimal("960.00")


def test_approval_re_checks_the_controls_at_the_moment_of_posting(eng, tmp_path):
    held = northwind_0418(tmp_path / "held.pdf")                      # ambiguous date: a hold
    b1 = eng.ingest([held])
    list(eng.process(b1))
    assert item(eng, f"{b1}-001").status == "hold"

    clean = northwind_0418(tmp_path / "clean.pdf", date_text="2026-11-12")   # same invoice number, now clean
    b2 = eng.ingest([clean])
    list(eng.process(b2))
    assert item(eng, f"{b2}-001").status == "posted"

    with pytest.raises(ReviewError, match="now rejected"):
        eng.review(f"{b1}-001", "approve_exception", actor="ana", role="ap_clerk", reason="Date confirmed")
    assert item(eng, f"{b1}-001").status == "hold"
    assert eng.ref.billed_amount("PO-2026-0418") == Decimal("3000.00")   # not posted twice


def test_reject_closes_a_held_invoice_without_posting(eng, tmp_path):
    bid = eng.ingest([northwind_0418(tmp_path / "amb.pdf")])
    list(eng.process(bid))
    iid = f"{bid}-001"
    eng.review(iid, "reject", actor="ana", role="ap_clerk", reason="Vendor says this was re-issued in January.")
    assert item(eng, iid).status == "rejected_by_review"
    assert eng.ref.billed_amount("PO-2026-0418") == Decimal("0.00")


def test_a_posted_invoice_cannot_be_reviewed(eng, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf"])
    list(eng.process(bid))
    with pytest.raises(ReviewError, match="posted"):
        eng.review(f"{bid}-001", "correct_field", actor="ana", role="ap_manager",
                   reason="Typo", field="total", value="1.00")


def test_a_reason_is_required_for_every_review_action(eng, tmp_path):
    bid = eng.ingest([northwind_0418(tmp_path / "amb.pdf")])
    list(eng.process(bid))
    with pytest.raises(ReviewError, match="reason is required"):
        eng.review(f"{bid}-001", "approve_exception", actor="ana", role="ap_manager", reason="   ")


# ---- audit trail -------------------------------------------------------------

def test_the_audit_trail_verifies_and_records_refusals(eng, tmp_path, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf", northwind_0418(tmp_path / "amb.pdf")])
    list(eng.process(bid))
    with pytest.raises(ReviewError):
        eng.review(f"{bid}-002", "approve_exception", actor="ana", role="ap_clerk", reason="")
    intact, bad_seq, message = eng.verify_audit()
    assert intact and bad_seq is None, message
    names = {e["event"] for e in eng.audit.read()}
    assert {"batch_started", "ingested", "extracted", "batch_processing", "decided", "posted",
            "review_refused"} <= names


def test_editing_the_audit_log_is_detected_and_located(eng, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf"])
    list(eng.process(bid))
    lines = eng.audit.path.read_text(encoding="utf-8").splitlines()
    target = next(n for n, line in enumerate(lines) if json.loads(line)["event"] == "decided")
    tampered = json.loads(lines[target])
    tampered["payload"]["decision"] = "REJECT"                  # someone rewrites a decision after the fact
    lines[target] = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
    eng.audit.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    intact, bad_seq, message = eng.verify_audit()
    assert not intact
    assert bad_seq == target + 1
    assert "altered" in message


def test_deleting_an_audit_entry_breaks_the_chain(eng, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf"])
    list(eng.process(bid))
    lines = eng.audit.path.read_text(encoding="utf-8").splitlines()
    del lines[1]
    eng.audit.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    intact, bad_seq, message = eng.verify_audit()
    assert not intact and bad_seq == 2
    assert "broken" in message or "out of order" in message


# ---- summary and reset ---------------------------------------------------------

def test_summary_counts_and_amounts_match_the_items(eng, tmp_path, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf", fixtures / "missing_po.pdf",
                      northwind_0418(tmp_path / "amb.pdf")])
    list(eng.process(bid))
    s = eng.summary(bid)
    assert s["invoices"] == 3 and s["posted"] == 1 and s["hold"] == 2
    assert s["released"] == "6696.00"
    assert s["held"] == str(Decimal("960.00") + Decimal("3240.00"))


def test_reset_restores_the_ledger_and_archives_the_audit_trail(eng, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf"])
    list(eng.process(bid))
    archived = eng.reset()
    assert archived is not None and archived.exists()
    assert len(archived.read_text(encoding="utf-8").splitlines()) >= 4   # the evidence is kept
    assert len(eng.ref.ledger) == 2                                       # back to the seed ledger
    assert eng.items() == []
    assert [e["event"] for e in eng.audit.read()] == ["reset"]
    assert eng.verify_audit()[0]


# ---- streamed events for the live views ---------------------------------------

def test_ingest_streams_one_event_per_file(eng, fixtures):
    events = list(eng.ingest_stream([fixtures / "std_northwind.pdf", fixtures / "missing_po.pdf"]))
    assert events[0]["event"] == "batch"
    ingested = [e for e in events if e["event"] == "ingested"]
    assert [e["file"] for e in ingested] == ["std_northwind.pdf", "missing_po.pdf"]
    assert ingested[0]["invoice_number"] == "NWI-88213"


def test_processing_streams_each_stage_before_the_decision(eng, fixtures):
    bid = eng.ingest([fixtures / "std_northwind.pdf"])
    events = list(eng.process(bid))
    assert events[0]["event"] == "start" and events[-1]["event"] == "decided"
    stages = [e["stage"] for e in events if e["event"] == "stage"]
    assert stages == ["Extraction", "Duplicate check", "Vendor master", "Invoice date", "PO reference",
                      "Arithmetic", "Line matching", "PO balance and tolerance"]
