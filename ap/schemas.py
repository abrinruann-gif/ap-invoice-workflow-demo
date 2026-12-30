"""Pydantic schemas: the shape every extracted invoice must have before any control runs."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field


class LineItem(BaseModel):
    description: str = Field(min_length=1)
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class ExtractedInvoice(BaseModel):
    """One invoice after extraction. Each field carries a confidence and a source (text, ocr, derived, llm, reviewer)."""

    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    po_number: str | None = None
    currency: str | None = None
    tax_included: bool = False
    tax_rate_pct: Decimal | None = None
    lines: list[LineItem] = Field(default_factory=list)
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    confidence: dict[str, float] = Field(default_factory=dict)
    source: dict[str, str] = Field(default_factory=dict)


class LLMLine(BaseModel):
    description: str
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal


class LLMExtraction(BaseModel):
    """What the LLM is allowed to return. Every field is optional: null means 'not stated'."""

    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    po_number: str | None = None
    currency: str | None = None
    tax_included: bool | None = None
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    lines: list[LLMLine] = Field(default_factory=list)
