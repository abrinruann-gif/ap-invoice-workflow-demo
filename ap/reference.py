"""Reference data: vendors, purchase orders with their lines, and the posted ledger.

The CSV files are the source of truth. Reset copies the seed files back into place.
"""

from __future__ import annotations

import csv
import re
import shutil
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher
from pathlib import Path

CENT = Decimal("0.01")
LEDGER_COLS = ["invoice_number", "vendor_id", "po_number", "invoice_date", "currency", "subtotal",
               "tax", "total", "file_sha256", "batch_id", "posted_at", "posted_by"]
LEDGER_LINE_COLS = ["invoice_number", "po_number", "po_line_no", "quantity", "amount"]
LEGAL_SUFFIXES = {"llc", "inc", "ltd", "gmbh", "co", "corp", "corporation", "company", "pvt"}


def money(value) -> Decimal:
    """Round any numeric text or Decimal to cents, half-up."""
    return Decimal(str(value).replace(",", "")).quantize(CENT, rounding=ROUND_HALF_UP)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def similarity(a: str, b: str) -> float:
    """0..1 similarity of two descriptions, ignoring case and punctuation."""
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def normalise_name(name: str) -> str:
    """'Summit Print & Signage LLC' and 'summit print and signage' compare equal."""
    words = _norm(str(name).replace("&", " and ")).split()
    return " ".join(w for w in words if w not in LEGAL_SUFFIXES)


@dataclass
class POLine:
    po_number: str
    line_no: int
    description: str
    quantity: Decimal | None
    unit_price: Decimal | None
    amount: Decimal


@dataclass
class PurchaseOrder:
    po_number: str
    vendor_id: str
    currency: str
    status: str
    description: str
    lines: list[POLine] = field(default_factory=list)

    @property
    def authorised(self) -> Decimal:
        return sum((line.amount for line in self.lines), Decimal("0.00"))


def _read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def reset_ledger(data_dir) -> None:
    """Restore the seed ledger. Used by reset and by the self-test."""
    d = Path(data_dir)
    shutil.copyfile(d / "ledger_seed.csv", d / "ledger.csv")
    shutil.copyfile(d / "ledger_lines_seed.csv", d / "ledger_lines.csv")


class Reference:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.ledger_path = self.dir / "ledger.csv"
        self.ledger_lines_path = self.dir / "ledger_lines.csv"
        if not self.ledger_path.exists() or not self.ledger_lines_path.exists():
            reset_ledger(self.dir)

        self.vendors: dict[str, dict] = {}
        for row in _read_csv(self.dir / "vendors.csv"):
            row["names"] = [row["vendor_name"]] + [a.strip() for a in row["aliases"].split("|") if a.strip()]
            self.vendors[row["vendor_id"]] = row

        self.pos: dict[str, PurchaseOrder] = {}
        for row in _read_csv(self.dir / "purchase_orders.csv"):
            self.pos[row["po_number"]] = PurchaseOrder(
                row["po_number"], row["vendor_id"], row["currency"], row["status"], row["description"])
        for row in _read_csv(self.dir / "po_lines.csv"):
            self.pos[row["po_number"]].lines.append(POLine(
                row["po_number"], int(row["line_no"]), row["description"],
                Decimal(row["quantity"]) if row["quantity"] else None,
                money(row["unit_price"]) if row["unit_price"] else None,
                money(row["amount"])))

        self.ledger: list[dict] = _read_csv(self.ledger_path)
        self.ledger_lines: list[dict] = _read_csv(self.ledger_lines_path)

    # ---- lookups -------------------------------------------------------
    def find_vendor(self, name: str) -> dict | None:
        key = normalise_name(name)
        for vendor in self.vendors.values():
            if any(normalise_name(n) == key for n in vendor["names"]):
                return vendor
        return None

    def billed_amount(self, po_number: str) -> Decimal:
        """Net amount already posted against a PO, from the ledger."""
        return sum((money(r["subtotal"]) for r in self.ledger if r["po_number"] == po_number),
                   Decimal("0.00"))

    def billed_line(self, po_number: str, line_no: int) -> tuple[Decimal, Decimal]:
        """(quantity, amount) already posted against one PO line."""
        qty, amt = Decimal("0"), Decimal("0.00")
        for r in self.ledger_lines:
            if r["po_number"] == po_number and r["po_line_no"] == str(line_no):
                if r["quantity"]:
                    qty += Decimal(r["quantity"])
                amt += money(r["amount"])
        return qty, amt

    def duplicate_invoice(self, vendor_id: str, invoice_number: str) -> dict | None:
        target = invoice_number.upper()
        for r in self.ledger:
            if r["vendor_id"] == vendor_id and r["invoice_number"].upper() == target:
                return r
        return None

    def file_posted(self, sha256: str) -> dict | None:
        for r in self.ledger:
            if sha256 and r["file_sha256"] == sha256:
                return r
        return None

    def best_line(self, po: PurchaseOrder, description: str) -> tuple[POLine | None, float]:
        best, best_score = None, 0.0
        for line in po.lines:
            score = similarity(description, line.description)
            if score > best_score:
                best, best_score = line, score
        return best, best_score

    # ---- candidate PO search (used when the invoice has no PO reference) --
    def candidate_pos(self, vendor_id: str, net: Decimal, line_descriptions: list[str],
                      tolerance: Decimal) -> list[dict]:
        """Open POs for this vendor, scored by amount fit (60%) and item-description match (40%)."""
        found = []
        for po in self.pos.values():
            if po.vendor_id != vendor_id or po.status != "OPEN":
                continue
            remaining = po.authorised - self.billed_amount(po.po_number)
            if abs(remaining - net) <= tolerance:
                amount_fit, amount_note = 1.0, "amount matches the open balance"
            elif net > 0 and remaining >= net:
                amount_fit, amount_note = 0.5, "amount fits within the open balance"
            else:
                amount_fit, amount_note = 0.0, "amount does not fit the open balance"
            desc_fit, desc_note = 0.0, "no item descriptions to compare"
            if line_descriptions and po.lines:
                desc_fit = sum(max(similarity(d, line.description) for line in po.lines)
                               for d in line_descriptions) / len(line_descriptions)
                desc_note = f"item descriptions match {desc_fit:.0%}"
            score = round(0.6 * amount_fit + 0.4 * desc_fit, 2)
            if score >= 0.5:
                found.append({"po_number": po.po_number, "score": score, "remaining": str(remaining),
                              "reason": f"{amount_note}; {desc_note}"})
        return sorted(found, key=lambda c: -c["score"])[:3]

    # ---- posting -------------------------------------------------------
    def post(self, header: dict, lines: list[dict]) -> None:
        """Append one approved invoice and its lines to the ledger files."""
        with self.ledger_path.open("a", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=LEDGER_COLS, lineterminator="\n").writerow(header)
        with self.ledger_lines_path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=LEDGER_LINE_COLS, lineterminator="\n")
            for line in lines:
                writer.writerow(line)
        self.ledger.append(header)
        self.ledger_lines.extend(lines)
