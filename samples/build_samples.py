"""Renders samples/scenarios.json into PDFs.

Layouts: A (labels on separate lines), B (reference block on the right), C (compact single reference line),
SCAN (an image-only page with no text layer, the way a scanner produces it).

Subtotals are the sum of the lines. Tax is the stated rate applied to the subtotal. A scenario can state a
total that does not match its lines (the arithmetic error), or mark prices as tax-inclusive.
"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

HERE = Path(__file__).resolve().parent
SCENARIOS = HERE / "scenarios.json"
W, H = letter
CENT = Decimal("0.01")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(value) -> str:
    return f"{money(value):,.2f}"


def compute(s: dict) -> dict:
    rows = []
    for desc, qty, unit, amount in s["lines"]:
        rows.append((desc, qty, None if unit is None else money(unit), money(amount)))
    subtotal = sum((r[3] for r in rows), Decimal("0.00"))
    rate = Decimal(s["tax_pct"])
    if s["tax_included"]:
        tax, total = None, subtotal
        tax_label = None
    else:
        tax = money(subtotal * rate / 100)
        tax_label = "Sales tax (exempt)" if rate == 0 else f"Sales tax ({s['tax_pct']}%)"
        total = money(s["stated_total"]) if s.get("stated_total") else subtotal + tax
    return {"rows": rows, "subtotal": subtotal, "tax": tax, "tax_label": tax_label, "total": total}


def total_label(s: dict) -> str:
    if s["tax_included"]:
        return f"Total (incl. {s['tax_pct']}% tax)"
    return {"A": "Total Due", "B": "Amount Due", "C": "Total"}.get(s["layout"], "Total Due")


def draw_table(c, s, d, top, headers):
    if s["tax_included"]:
        c.setFont("Helvetica", 9)
        c.drawString(50, top + 18, f"Prices include {s['tax_pct']}% VAT")
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(50, top, headers[0])
    c.drawRightString(400, top, headers[1])
    c.drawRightString(480, top, headers[2])
    c.drawRightString(560, top, headers[3])
    c.line(50, top - 5, 560, top - 5)
    c.setFont("Helvetica", 10)
    y = top - 21
    for desc, qty, unit, amount in d["rows"]:
        c.drawString(50, y, desc)
        if qty is not None:
            c.drawRightString(400, y, str(qty))
        if unit is not None:
            c.drawRightString(480, y, fmt(unit))
        c.drawRightString(560, y, fmt(amount))
        y -= 16
    y -= 6
    c.line(360, y + 11, 560, y + 11)
    totals = []
    if not s["tax_included"]:
        totals.append(("Subtotal", d["subtotal"], False))
        totals.append((d["tax_label"], d["tax"], False))
    totals.append((total_label(s), d["total"], True))
    for label, value, bold in totals:
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        c.drawRightString(470, y, label)
        c.drawRightString(560, y, f"${fmt(value)}")
        y -= 16


def draw_a(c, s, d):
    c.setFont("Helvetica-Bold", 15)
    c.drawString(50, H - 62, s["vendor"])
    c.setFont("Helvetica", 9)
    c.drawString(50, H - 76, s["address"][0])
    c.drawString(50, H - 88, s["address"][1])
    c.setFont("Helvetica-Bold", 18)
    c.drawCentredString(W / 2, H - 130, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(50, H - 160, "Bill to: Halden Manufacturing Inc., 88 Foundry Road, Pittsburgh, PA 15201")
    y = H - 182
    if s["number"]:
        c.drawString(50, y, f"Invoice No: {s['number']}")
        y -= 14
    c.drawString(50, y, f"Invoice Date: {s['date_display']}")
    y -= 14
    if s["po"]:
        c.drawString(50, y, f"PO Number: {s['po']}")
    draw_table(c, s, d, H - 262, ("Description", "Qty", "Unit price", "Amount"))


def draw_b(c, s, d):
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, H - 62, s["vendor"])
    c.setFont("Helvetica", 9)
    c.drawString(50, H - 76, s["address"][0])
    c.drawString(50, H - 88, s["address"][1])
    c.setFont("Helvetica-Bold", 18)
    c.drawRightString(560, H - 124, "INVOICE")
    c.setFont("Helvetica", 10)
    refs = [f"Invoice # {s['number']}", f"Date: {s['date_display']}"]
    if s["po"]:
        refs.append(f"Your PO: {s['po']}")
    refs.append("Terms: Net 30")
    for i, text in enumerate(refs):
        c.drawRightString(560, H - 146 - i * 14, text)
    c.drawString(50, H - 224, "Bill to: Halden Manufacturing Inc., Pittsburgh, PA")
    draw_table(c, s, d, H - 264, ("Item", "Qty", "Rate", "Amount"))


def draw_c(c, s, d):
    c.setFont("Helvetica-Bold", 13)
    c.drawString(50, H - 62, s["vendor"])
    c.setFont("Helvetica", 9)
    c.drawString(50, H - 76, s["address"][0])
    c.drawString(50, H - 88, s["address"][1])
    c.setFont("Helvetica", 9.5)
    line = f"Inv. No. {s['number']}      Invoice Date {s['date_display']}"
    if s["po"]:
        line += f"      P.O. #: {s['po']}"
    c.drawString(50, H - 118, line)
    draw_table(c, s, d, H - 166, ("Service description", "Qty", "Rate", "Amount"))


def render_pdf(path: Path, s: dict, d: dict) -> None:
    c = canvas.Canvas(str(path), pagesize=letter)
    c.setTitle(f"Invoice {s['number']}")
    {"A": draw_a, "B": draw_b, "C": draw_c}[s["layout"]](c, s, d)
    c.showPage()
    c.save()


def _font(size: int):
    for candidate in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                      "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"):
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default(size=size)


def render_scan(path: Path, s: dict, d: dict) -> None:
    """An image-only page at 150 dpi with a slight skew. There is no text layer to read."""
    img = Image.new("L", (1275, 1650), 255)
    draw = ImageDraw.Draw(img)
    big, body, small = _font(54), _font(32), _font(28)
    draw.text((90, 110), s["vendor"], font=big, fill=0)
    draw.text((90, 190), s["address"][0], font=small, fill=0)
    draw.text((90, 230), s["address"][1], font=small, fill=0)
    draw.text((90, 330), "INVOICE", font=big, fill=0)
    draw.text((90, 430), f"Invoice No: {s['number']}", font=body, fill=0)
    draw.text((90, 472), f"Invoice Date: {s['date_display']}", font=body, fill=0)
    draw.text((90, 514), f"PO Number: {s['po']}", font=body, fill=0)
    y = 620
    for x, head in ((90, "Description"), (760, "Qty"), (940, "Unit price"), (1130, "Amount")):
        draw.text((x, y), head, font=small, fill=0)
    y += 50
    for desc, qty, unit, amount in d["rows"]:
        draw.text((90, y), desc, font=body, fill=0)
        if qty is not None:
            draw.text((760, y), str(qty), font=body, fill=0)
        if unit is not None:
            draw.text((940, y), fmt(unit), font=body, fill=0)
        draw.text((1130, y), fmt(amount), font=body, fill=0)
        y += 56
    y += 30
    rows = [("Subtotal", d["subtotal"]), (d["tax_label"], d["tax"]), ("Total Due", d["total"])]
    for label, value in rows:
        if value is None:
            continue
        draw.text((760, y), label, font=body, fill=0)
        draw.text((1130, y), fmt(value), font=body, fill=0)
        y += 56
    img = img.rotate(0.4, resample=Image.Resampling.BICUBIC, fillcolor=255).convert("RGB")
    img.save(path, "PDF", resolution=150.0)


def build() -> list[Path]:
    scenarios = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    written = []
    for s in scenarios:
        d = compute(s)
        path = HERE / s["file"]
        if s["layout"] == "SCAN":
            render_scan(path, s, d)
        else:
            render_pdf(path, s, d)
        written.append(path)
        print(f"{s['id']:<8} {s['file']:<44} total {fmt(d['total']):>12}")
    return written


if __name__ == "__main__":
    files = build()
    print(f"\n{len(files)} invoices written to {HERE}")
