"""Extraction test fixtures, written to tests/fixtures/. Slice 6 extends these into the full scenario set."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

TEXT_FIXTURES: dict[str, list[list[str]]] = {
    # Standard layout, labels in the common style, day-first date that can only be read one way.
    "std_northwind.pdf": [[
        "Northwind Industrial Supplies LLC",
        "1200 Commerce Park Drive, Columbus, OH 43215",
        "INVOICE",
        "Invoice No: NWI-88213",
        "Invoice Date: 15-12-2026",
        "PO Number: PO-2026-0412",
        "Bill to: Halden Manufacturing Inc.",
        "Description Qty Unit price Amount",
        "M8 hex bolts, box of 100 40 85.00 3,400.00",
        "Stainless washers, pack of 500 12 100.00 1,200.00",
        "Thread-lock compound, 50 ml 20 80.00 1,600.00",
        "Subtotal $6,200.00",
        "Sales tax (8%) $496.00",
        "Total Due $6,696.00",
    ]],
    # Different label style: 'Document No', 'Date issued', 'Your PO', 'Amount due', 'VAT'.
    "label_variants.pdf": [[
        "ABC Industrial Supplies Inc.",
        "Document No: INV-1042",
        "Date issued: 02 Dec 2026",
        "Your PO: PO-205",
        "Description Qty Rate Amount",
        "Industrial pump IP-200 2 1,000.00 2,000.00",
        "Freight charge 1 150.00 150.00",
        "Net amount $2,150.00",
        "VAT (8%) $172.00",
        "Amount due $2,322.00",
    ]],
    # Tax included in the total: no separate tax line, rate stated in the text.
    "tax_included.pdf": [[
        "Maple Office Solutions Ltd.",
        "TAX INVOICE",
        "Invoice number: MOS-5501",
        "Invoice date: 2026-12-10",
        "PO: PO-2026-0480",
        "Prices include 8% VAT",
        "Description Qty Unit price Amount",
        "Standing desk 1.2m 3 1,080.00 3,240.00",
        "Ergonomic chair 4 540.00 2,160.00",
        "Total (incl. 8% tax) $5,400.00",
    ]],
    # Day and month could be swapped: must be flagged, not silently guessed.
    "ambiguous_date.pdf": [[
        "Acme Paper Co",
        "Invoice No: AP-7781",
        "Invoice Date: 03-04-2026",
        "PO Number: PO-2026-0301",
        "Description Qty Unit price Amount",
        "Copier paper case 10 100.00 1,000.00",
        "Subtotal $1,000.00",
        "Total $1,000.00",
    ]],
    # No PO reference anywhere on the invoice.
    "missing_po.pdf": [[
        "Cobalt Facilities Services LLC",
        "Invoice No: CFS-7790",
        "Invoice Date: 12/19/2026",
        "Description Qty Rate Amount",
        "HVAC filter replacement 10 96.00 960.00",
        "Subtotal $960.00",
        "Sales tax (exempt) $0.00",
        "Total $960.00",
    ]],
    # The invoice number appears only as an unlabelled reference, so the rules cannot read it.
    "llm_gap.pdf": [[
        "Cobalt Facilities Services LLC",
        "Ref CFS-7790",
        "Invoice Date: 12/19/2026",
        "Description Qty Rate Amount",
        "HVAC filter replacement 10 96.00 960.00",
        "Subtotal $960.00",
        "Sales tax (exempt) $0.00",
        "Total $960.00",
    ]],
    # Two pages of text; the invoice number repeats on both; the lines continue across the break.
    "two_page_text.pdf": [
        [
            "Brightline Logistics Inc.",
            "Invoice No: BLG-5600",
            "Invoice Date: 14 Dec 2026",
            "PO Number: PO-2026-0455",
            "Description Qty Rate Amount",
            "LTL freight Zone 3 30 100.00 3,000.00",
            "LTL freight Zone 5 20 120.00 2,400.00",
        ],
        [
            "Invoice No: BLG-5600",
            "LTL freight Zone 7 15 150.00 2,250.00",
            "Subtotal $7,650.00",
            "Sales tax (7.25%) $554.63",
            "Total Due $8,204.63",
        ],
    ],
}

SCAN_FIXTURES: dict[str, list[list[str]]] = {
    # Image-only, two pages, no text layer. Every page must be read.
    "scan_two_page.pdf": [
        [
            "Northwind Industrial Supplies LLC",
            "INVOICE",
            "Invoice No: NWI-88214",
            "Invoice Date: 2026-12-03",
            "PO Number: PO-2026-0418",
            "Description Qty Unit price Amount",
            "Thread-lock compound, 50 ml 25 80.00 2,000.00",
            "Stainless washers, pack of 500 10 100.00 1,000.00",
        ],
        [
            "Invoice No: NWI-88214   Page 2 of 2",
            "Subtotal $3,000.00",
            "Sales tax (8%) $240.00",
            "Total Due $3,240.00",
        ],
    ],
}


def _font(size: int):
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"):
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def write_text_pdf(path: Path, pages: list[list[str]]) -> None:
    c = canvas.Canvas(str(path), pagesize=letter)
    for lines in pages:
        y = 740
        for i, line in enumerate(lines):
            c.setFont("Helvetica-Bold" if i == 0 else "Helvetica", 13 if i == 0 else 10)
            c.drawString(50, y, line)
            y -= 24 if i == 0 else 16
        c.showPage()
    c.save()


def write_scan_pdf(path: Path, pages: list[list[str]]) -> None:
    images = []
    for lines in pages:
        img = Image.new("L", (1275, 1650), 255)          # letter at 150 dpi
        draw = ImageDraw.Draw(img)
        y = 110
        for i, line in enumerate(lines):
            draw.text((90, y), line, font=_font(44 if i == 0 else 30), fill=0)
            y += 90 if i == 0 else 56
        images.append(img.rotate(0.3, resample=Image.Resampling.BICUBIC, fillcolor=255).convert("RGB"))
    images[0].save(path, "PDF", resolution=150.0, save_all=True, append_images=images[1:])


def build() -> Path:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    for name, pages in TEXT_FIXTURES.items():
        write_text_pdf(FIXTURE_DIR / name, pages)
    for name, pages in SCAN_FIXTURES.items():
        write_scan_pdf(FIXTURE_DIR / name, pages)
    return FIXTURE_DIR


if __name__ == "__main__":
    print(build())
