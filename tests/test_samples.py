import json
import shutil
from decimal import Decimal
from pathlib import Path

import pdfplumber
import pytest

from ap.config import ROOT
from ap.engine import Engine

SAMPLES = ROOT / "samples"
SCENARIOS = json.loads((SAMPLES / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
BY_FILE = {s["file"]: s for s in SCENARIOS}


def page_text(path: Path) -> str:
    with pdfplumber.open(str(path)) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages)


@pytest.fixture(scope="session")
def batch(tmp_path_factory):
    """Runs the whole synthetic set as one batch, uploaded in reverse order, on an isolated project."""
    root = tmp_path_factory.mktemp("synthetic")
    shutil.copytree(ROOT / "data", root / "data")
    shutil.copytree(ROOT / "config", root / "config")
    eng = Engine(root=root)
    files = sorted(SAMPLES.glob("*.pdf"))[::-1]
    bid = eng.ingest(files)
    list(eng.process(bid))
    return eng, bid


def item_for(eng, bid, file_name):
    return next(i for i in eng.items(bid) if i.file_name == file_name)


def test_every_scenario_has_its_pdf():
    missing = [s["file"] for s in SCENARIOS if not (SAMPLES / s["file"]).exists()]
    assert missing == []
    assert len(SCENARIOS) == 15          # the brief's ten, the split chain, and two extra variants


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["id"])
def test_the_pdf_shows_the_condition_its_scenario_declares(scenario):
    path = SAMPLES / scenario["file"]
    text = page_text(path)
    if scenario["layout"] == "SCAN":
        assert text.strip() == "", "a scanned invoice must have no machine-readable text"
        return
    assert scenario["vendor"] in text
    assert scenario["number"] in text
    if scenario["po"] is None:
        assert "PO-" not in text, "a missing-PO invoice must not quote any PO"
    else:
        assert scenario["po"] in text
    if scenario["tax_included"]:
        assert f"incl. {scenario['tax_pct']}% tax" in text or f"Prices include {scenario['tax_pct']}% VAT" in text
        assert "Subtotal" not in text, "a tax-inclusive invoice shows the total only"
    if scenario.get("stated_total"):
        assert f"${scenario['stated_total']}" in text or f"${Decimal(scenario['stated_total']):,.2f}" in text


def test_the_whole_set_decides_as_the_authored_expectations_say(batch):
    eng, bid = batch
    failures = []
    for s in SCENARIOS:
        it = item_for(eng, bid, s["file"])
        holds = sorted({f["code"] for f in it.report["findings"] if f["severity"] in ("hold", "reject")})
        infos = {f["code"] for f in it.report["findings"] if f["severity"] == "info"}
        if it.decision != s["expect"]:
            failures.append(f"{s['id']}: expected {s['expect']}, got {it.decision} ({it.report['headline'][:90]})")
        if holds != sorted(s["hold_codes"]):
            failures.append(f"{s['id']}: expected holds {sorted(s['hold_codes'])}, got {holds}")
        missing_info = set(s["info_codes"]) - infos
        if missing_info:
            failures.append(f"{s['id']}: missing info codes {sorted(missing_info)}")
    assert failures == [], "\n".join(failures)


def test_approved_invoices_are_posted_and_holds_are_not(batch):
    eng, bid = batch
    for s in SCENARIOS:
        it = item_for(eng, bid, s["file"])
        if s["expect"] == "APPROVE":
            assert it.status == "posted", s["id"]
        else:
            assert it.status != "posted", s["id"]


def test_the_split_chain_tracks_cumulative_billing_in_date_order(batch):
    eng, bid = batch
    a = item_for(eng, bid, "CHAIN-A_maple_split_part1.pdf").report["balance"]
    b = item_for(eng, bid, "CHAIN-B_maple_split_part2.pdf").report["balance"]
    c = item_for(eng, bid, "CHAIN-C_maple_split_part3.pdf").report["balance"]
    assert (a["cumulative"], b["cumulative"], c["cumulative"]) == ("4000.00", "7000.00", "11000.00")
    assert c["remaining_before"] == "3000.00"          # the brief's "remaining balance"
    assert c["excess"] == "1000.00"


def test_a_tax_inclusive_invoice_posts_its_net_amount(batch):
    eng, bid = batch
    rows = [r for r in eng.ref.ledger if r["invoice_number"] == "MOS-5501"]
    assert len(rows) == 1
    assert rows[0]["subtotal"] == "1500.00"            # the PO's basis, not the 1,620.00 gross total
    lines = [r for r in eng.ref.ledger_lines if r["invoice_number"] == "MOS-5501"]
    assert lines and lines[0]["amount"] == "1500.00"
