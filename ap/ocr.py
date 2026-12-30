"""Page text for one PDF: the text layer where it exists, Tesseract OCR where it does not.

Each page is decided on its own, so one PDF can mix born-digital and scanned pages. Every page is
read. OCR confidence is the mean word confidence Tesseract reports for that page (0..1).
"""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pdfplumber

TEXT_MIN_CHARS = 40
OCR_DPI = 300


@dataclass
class PageText:
    number: int
    text: str
    source: str            # "text", "ocr" or "none"
    confidence: float      # 1.0 for a text layer; mean OCR word confidence; 0.0 if unreadable
    error: str | None = None


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def ocr_image(image_path: Path) -> tuple[str, float]:
    """Run Tesseract on one page image. Returns (text, mean word confidence)."""
    proc = subprocess.run(
        ["tesseract", str(image_path), "stdout", "--psm", "6", "tsv"],
        capture_output=True, text=True, timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:200] or "tesseract failed")
    reader = csv.DictReader(io.StringIO(proc.stdout), delimiter="\t", quoting=csv.QUOTE_NONE)
    lines: dict[tuple, list[str]] = {}
    confs: list[float] = []
    for row in reader:
        word = (row.get("text") or "").strip()
        conf = float(row.get("conf") or -1)
        if row.get("level") != "5" or not word or conf < 0:
            continue
        lines.setdefault((row["block_num"], row["par_num"], row["line_num"]), []).append(word)
        confs.append(conf / 100)
    text = "\n".join(" ".join(words) for words in lines.values())
    mean = sum(confs) / len(confs) if confs else 0.0
    return text, round(mean, 3)


def read_pages(path: Path | str, ocr_enabled: bool = True) -> list[PageText]:
    pages: list[PageText] = []
    with pdfplumber.open(str(path)) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            text = page.extract_text() or ""
            if len(text.strip()) >= TEXT_MIN_CHARS:
                pages.append(PageText(number, text, "text", 1.0))
                continue
            if not (ocr_enabled and tesseract_available()):
                pages.append(PageText(number, "", "none", 0.0,
                                      "no text layer, and OCR is not available on this machine"))
                continue
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    image = Path(tmp) / f"page{number}.png"
                    page.to_image(resolution=OCR_DPI).save(str(image))
                    text, conf = ocr_image(image)
            except Exception as exc:  # one bad page must not stop the rest of the document
                pages.append(PageText(number, "", "none", 0.0, f"OCR failed: {str(exc)[:120]}"))
                continue
            if len(text.strip()) < TEXT_MIN_CHARS:
                pages.append(PageText(number, text, "none", 0.0, "OCR found no readable text"))
                continue
            pages.append(PageText(number, text, "ocr", conf))
    return pages
