"""Optional LLM fill for fields the rules could not read. Off unless enabled.

Guardrails
  - It fills only fields that are missing or below the confidence floor. It never overrides a confident reading.
  - A value is accepted only if it appears in the document text. Numbers are matched on their digits, so a
    figure that is not on the page is rejected, whatever the model says.
  - Every field it fills gets an LLM_FILLED review note. The model proposes; the rules and a person decide.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from decimal import Decimal

from ap.extract import LABEL, ExtractionResult, Issue, norm_po, parse_date
from ap.reference import money
from ap.schemas import LineItem, LLMExtraction

SYSTEM_PROMPT = (
    "You extract fields from an invoice. Reply with one JSON object and nothing else: no prose, no code fences. "
    "Keys: vendor_name, invoice_number, invoice_date, po_number, currency, tax_included, subtotal, tax, total, "
    "lines. lines is a list of objects with description, quantity, unit_price and amount. "
    "Copy every text value exactly as printed in the document, and copy dates exactly as printed. "
    "Write numbers without currency symbols or thousands separators. "
    "Use null for anything the document does not state. Never calculate, infer or guess a value."
)
FILLABLE = ["vendor_name", "invoice_number", "invoice_date", "po_number", "currency", "subtotal", "tax", "total"]
TEXT_FIELDS = {"vendor_name", "invoice_number", "po_number", "currency"}


def build_user_prompt(text: str) -> str:
    return "Invoice text:\n<<<\n" + text + "\n>>>"


def _squash(s: str) -> str:
    return " ".join(str(s).lower().split())


def grounded_text(value: str, text: str) -> bool:
    """True only if the value appears in the document text (case and spacing ignored)."""
    v = _squash(value)
    return bool(v) and v in _squash(text)


def grounded_number(value: Decimal, text: str) -> bool:
    """True only if the number appears on the page in one of its common printed forms."""
    forms = {f"{value:,.2f}", f"{value:.2f}", f"{value:,.0f}", f"{value:.0f}"}
    return any(re.search(rf"(?<![\d.,]){re.escape(f)}(?!\d)", text) for f in forms)


def parse_model_reply(reply: str) -> LLMExtraction:
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", reply.strip())
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("the reply contains no JSON object")
    return LLMExtraction.model_validate_json(s[start:end + 1])


def fill_from_llm(result: ExtractionResult, call_model) -> dict:
    """Fill gaps from the model. Mutates result.invoice and result.notes. Returns a status record."""
    ex = result.cfg["extraction"]
    floor = ex["min_field_confidence"]
    conf = ex["llm_fill_confidence"]
    order = ex.get("date_order", "MDY")
    text = result.text
    inv = result.invoice

    try:
        reply = call_model(SYSTEM_PROMPT, build_user_prompt(text))
    except Exception as exc:
        return {"status": "unavailable", "message": str(exc)[:200], "filled": [], "rejected": []}
    try:
        extracted = parse_model_reply(reply)
    except Exception as exc:
        return {"status": "bad reply", "message": str(exc)[:200], "filled": [], "rejected": []}

    filled: list[str] = []
    rejected: list[dict] = []

    def reject(name: str, raw) -> None:
        rejected.append({"field": name, "value": str(raw), "reason": "not found in the document text"})
        result.notes.append(Issue(name, "LLM_REJECTED", "info",
                                  f"AI suggested {LABEL[name]} '{raw}', which is not in the document. Discarded."))

    for name in FILLABLE:
        current = getattr(inv, name)
        if current is not None and inv.confidence.get(name, 0.0) >= floor:
            continue                                   # never override a confident reading
        raw = getattr(extracted, name)
        if raw in (None, ""):
            continue
        if name == "invoice_date":
            if not grounded_text(str(raw), text):
                reject(name, raw)
                continue
            value, _ = parse_date(str(raw), order)
            if value is None:
                reject(name, raw)
                continue
        elif name in TEXT_FIELDS:
            if not grounded_text(str(raw), text):
                reject(name, raw)
                continue
            value = norm_po(str(raw)) if name == "po_number" else str(raw).strip()
            if name == "invoice_number":
                value = value.upper()
        else:
            value = money(raw)
            if not grounded_number(value, text):
                reject(name, raw)
                continue
        setattr(inv, name, value)
        inv.confidence[name] = conf
        inv.source[name] = "llm"
        filled.append(name)
        result.notes.append(Issue(name, "LLM_FILLED", "review",
                                  f"{LABEL[name]} was filled from the document by AI ('{raw}'). "
                                  "Verify it against the original."))

    if not inv.lines and extracted.lines:
        for li in extracted.lines:
            if li.description.strip() and grounded_number(money(li.amount), text):
                inv.lines.append(LineItem(description=li.description.strip(), quantity=li.quantity,
                                          unit_price=li.unit_price, amount=money(li.amount), confidence=conf))
        if inv.lines:
            filled.append("lines")
            result.notes.append(Issue("lines", "LLM_FILLED", "review",
                                      f"{len(inv.lines)} line item(s) were filled from the document by AI. "
                                      "Verify them against the original."))

    return {"status": "ok", "filled": filled, "rejected": rejected}


def anthropic_caller(model: str):
    """Returns a function that calls the Anthropic Messages API. Needs ANTHROPIC_API_KEY in the environment."""

    def call(system: str, user: str) -> str:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set, so the AI fill is off")
        body = json.dumps({"model": model, "max_tokens": 1200, "system": system,
                           "messages": [{"role": "user", "content": user}]}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=body, method="POST",
            headers={"content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return "".join(b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text")

    return call
