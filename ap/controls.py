"""Deterministic AP controls: the rules that decide Approve, Hold or Reject.

Nothing here is probabilistic. Each stage reads the extraction and the reference data and returns findings.
Severity:
  reject  must not be paid: duplicate, cancelled PO, PO issued to another vendor
  hold    a person must decide, or the invoice must be corrected: unregistered or blocked vendor, missing PO,
          over-billing, line or price mismatch, arithmetic error, uncertain extraction
  info    recorded for the audit trail only
Decision: any reject -> REJECT; any hold -> HOLD; otherwise APPROVE.

A reject stops the run. A hold does not, so the reviewer sees every problem at once. A check whose input is
missing is reported as not evaluated. It is never silently passed.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal

from ap.extract import ExtractionResult
from ap.reference import PurchaseOrder, Reference, money, normalise_name
from ap.schemas import ExtractedInvoice

ACTIONS = {
    "MISSING": "Obtain the missing field from the vendor or the source document before release.",
    "LOW_CONFIDENCE": "Check the value against the original document and confirm it.",
    "OCR_CONFIDENCE": "Check the value against the scanned image and confirm it.",
    "AMBIGUOUS_DATE": "Confirm the invoice date with the vendor.",
    "CONFLICT": "Check which value is correct on the original document.",
    "CURRENCY_ASSUMED": "Confirm the invoice currency.",
    "LLM_FILLED": "Verify the AI-filled value against the original document.",
    "PAGE_UNREADABLE": "Obtain a readable copy of the missing page.",
    "NO_TEXT": "Route to data entry to key the invoice, or request a readable copy.",
    "UNREADABLE_FILE": "Route to data entry to key the invoice, or request a readable copy.",
    "TAX_RATE_UNKNOWN": "Confirm the tax rate with the vendor.",
}


# The headline and next steps lead with the most financially significant hold, not the first in stage order.
HOLD_PRIORITY = ["OVER_BILLED", "TOTAL_MISMATCH", "VENDOR_BLOCKED", "VENDOR_UNREGISTERED", "PO_MISSING",
                 "PO_NOT_FOUND", "NEAR_DUPLICATE", "PRICE_VARIANCE", "LINE_OVER_AMOUNT", "LINE_OVER_QUANTITY",
                 "LINE_NOT_ON_PO"]


def _by_priority(findings: list) -> list:
    rank = {code: i for i, code in enumerate(HOLD_PRIORITY)}
    return sorted(findings, key=lambda f: rank.get(f.code, len(HOLD_PRIORITY)))


class NotEvaluated(Exception):
    """Raised by a stage whose input is missing. The stage is reported as not evaluated."""


@dataclass
class Finding:
    severity: str                # reject | hold | info
    code: str
    message: str
    action: str = ""
    stage: str = ""


@dataclass
class StageResult:
    stage: str
    status: str                  # passed | flagged | stopped | skipped
    summary: str
    findings: list = field(default_factory=list)


@dataclass
class ControlReport:
    decision: str                # APPROVE | HOLD | REJECT
    headline: str
    stages: list
    next_steps: list
    line_matches: list
    balance: dict
    candidates: list
    amounts: dict
    not_evaluated: list

    @property
    def findings(self) -> list[Finding]:
        return [f for s in self.stages for f in s.findings]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["findings"] = [asdict(f) for f in self.findings]   # flat list for the audit log and the UI
        return json.loads(json.dumps(data, default=str))


@dataclass
class Ctx:
    result: ExtractionResult
    ref: Reference
    cfg: dict
    sha256: str
    inv: ExtractedInvoice
    vendor: dict | None
    po: PurchaseOrder | None
    ocr_used: bool
    candidates: list = field(default_factory=list)
    line_matches: list = field(default_factory=list)
    balance: dict = field(default_factory=dict)


def fmt(value) -> str:
    if value is None:
        return "n/a"
    v = Decimal(str(value))
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def _s(value) -> str | None:
    return None if value is None else str(value)


def header_tolerance(authorised: Decimal, cfg: dict) -> Decimal:
    """The lesser of a percentage of the PO value and a fixed cap. The cap stops large POs drifting unchecked."""
    pct = Decimal(str(cfg["tolerance"]["pct_of_po"]))
    cap = Decimal(str(cfg["tolerance"]["max_abs_usd"]))
    return min(money(authorised * pct / 100), cap)


def _currency_corroborated(c: Ctx) -> bool:
    """A currency the invoice does not state clearly (OCR dropped the symbol, or none is printed) is accepted
    only when the PO and the vendor master both use the same currency: two independent records agree."""
    if not c.cfg.get("currency_corroboration", False):
        return False
    if not (c.po and c.vendor and c.inv.currency):
        return False
    return c.po.currency == c.inv.currency == c.vendor["currency"]


# ---- stages ----------------------------------------------------------------

def _stage_extraction(c: Ctx):
    findings: list[Finding] = []
    for issue in c.result.issues():
        if issue.field == "po_number" and issue.code == "MISSING":
            continue          # the PO stage reports a missing PO, with candidates
        if issue.field == "currency" and issue.code in ("OCR_CONFIDENCE", "CURRENCY_ASSUMED") \
                and _currency_corroborated(c):
            findings.append(Finding("info", "CURRENCY_CORROBORATED",
                                    f"The invoice does not state its currency clearly ({issue.code}). The PO and "
                                    f"the vendor master both use {c.inv.currency}, so it is accepted."))
            continue
        severity = "info" if issue.severity == "info" else "hold"
        findings.append(Finding(severity, issue.code, issue.message, ACTIONS.get(issue.code, "")))
    flagged = sum(1 for f in findings if f.severity == "hold")
    summary = (f"{flagged} field(s) need checking" if flagged
               else "All fields read with sufficient confidence")
    return summary, findings


def _near_duplicate(c: Ctx) -> dict | None:
    inv = c.inv
    if not c.vendor or inv.total is None or inv.invoice_date is None:
        return None
    window = c.cfg["near_duplicate_window_days"]
    for row in c.ref.ledger:
        if row["vendor_id"] != c.vendor["vendor_id"]:
            continue
        if row["invoice_number"].upper() == (inv.invoice_number or "").upper():
            continue                              # an exact repeat is the duplicate rule, not this one
        if money(row["total"]) != inv.total:
            continue
        if abs((inv.invoice_date - date.fromisoformat(row["invoice_date"])).days) <= window:
            return row
    return None


def _stage_duplicate(c: Ctx):
    findings: list[Finding] = []
    inv = c.inv
    if c.sha256:
        posted = c.ref.file_posted(c.sha256)
        if posted:
            findings.append(Finding("reject", "DUPLICATE_FILE",
                                    f"This exact file was already posted as {posted['invoice_number']} "
                                    f"(batch {posted['batch_id']}).",
                                    "Do not pay. Find out why the same file arrived twice."))
    if inv.invoice_number and c.vendor:
        dup = c.ref.duplicate_invoice(c.vendor["vendor_id"], inv.invoice_number)
        if dup:
            findings.append(Finding("reject", "DUPLICATE_INVOICE",
                                    f"{inv.invoice_number} from {c.vendor['vendor_id']} was already posted on "
                                    f"{dup['invoice_date']} against {dup['po_number']} for {fmt(dup['total'])}.",
                                    "Do not pay. Confirm the original payment, then tell the vendor it is a duplicate."))
    elif inv.invoice_number:
        findings.append(Finding("info", "DUPLICATE_NOT_EVALUATED",
                                "The vendor is not registered, so only the file fingerprint was compared."))
    near = _near_duplicate(c)
    if near:
        findings.append(Finding("hold", "NEAR_DUPLICATE",
                                f"A different invoice number ({near['invoice_number']}) from the same vendor was "
                                f"posted for {fmt(near['total'])} on {near['invoice_date']}. This may be a re-bill.",
                                "Check the two invoices side by side before release."))
    if any(f.severity == "reject" for f in findings):
        summary = "Duplicate of an invoice already posted"
    elif near:
        summary = "Possible re-bill of an invoice already posted"
    elif any(f.code == "DUPLICATE_NOT_EVALUATED" for f in findings):
        summary = "File fingerprint checked; invoice-number check needs a registered vendor"
    else:
        summary = "No prior posting found"
    return summary, findings


def _stage_vendor(c: Ctx):
    name = c.inv.vendor_name
    if not name:
        raise NotEvaluated("the vendor name was not read")
    if c.vendor is None:
        return f"'{name}' is not in the vendor master", [Finding(
            "hold", "VENDOR_UNREGISTERED", f"'{name}' is not in the vendor master.",
            "Route to vendor onboarding: verify the legal name, bank details and tax ID. Do not pay until onboarded.")]
    if c.vendor["status"] != "active":
        return f"{c.vendor['vendor_id']} is {c.vendor['status']}", [Finding(
            "hold", "VENDOR_BLOCKED", f"{c.vendor['vendor_name']} is {c.vendor['status']} in the vendor master.",
            "Do not pay until Procurement clears the vendor status.")]
    return f"Matched {c.vendor['vendor_id']} {c.vendor['vendor_name']} (active)", []


def _stage_dates(c: Ctx):
    d = c.inv.invoice_date
    if d is None:
        raise NotEvaluated("the invoice date was not read")
    as_of = c.cfg["dates"]["as_of"]
    ref = date.fromisoformat(as_of) if as_of else date.today()
    limit = c.cfg["dates"]["stale_after_days"]
    age = (ref - d).days
    if d > ref:
        return f"Dated {d:%d %b %Y}, after the processing date", [Finding(
            "hold", "FUTURE_DATED", f"The invoice is dated {d:%d %b %Y}, after the processing date {ref:%d %b %Y}.",
            "Confirm the invoice date with the vendor before release.")]
    if age > limit:
        return f"Dated {d:%d %b %Y}, {age} days old", [Finding(
            "hold", "STALE_INVOICE", f"The invoice is {age} days old (limit {limit} days).",
            "Confirm the service was delivered in the period, and that this is not a late re-bill.")]
    return f"Dated {d:%d %b %Y}, {age} days before processing", []


def _candidate_pos(c: Ctx) -> list[dict]:
    if c.vendor is None or c.inv.subtotal is None:
        return []
    net = c.inv.subtotal
    tol = header_tolerance(net, c.cfg)
    return c.ref.candidate_pos(c.vendor["vendor_id"], net, [ln.description for ln in c.inv.lines], tol)


def _stage_po(c: Ctx):
    inv = c.inv
    findings: list[Finding] = []
    # OCR can misread a name, so a vendor mismatch read from a scan is a hold to check, not a reject.
    mismatch_severity = "hold" if c.ocr_used else "reject"

    if not inv.po_number:
        c.candidates = _candidate_pos(c)
        if c.candidates:
            best = c.candidates[0]
            message = (f"The invoice has no PO reference. The most likely match is {best['po_number']} "
                       f"({best['reason']}; score {best['score']:.0%}).")
            action = ("The requester confirms the PO, then the invoice is re-run. Candidates: "
                      + ", ".join(x["po_number"] for x in c.candidates) + ".")
        elif c.vendor is None:
            message = ("The invoice has no PO reference. The vendor is not registered, so no candidate PO "
                       "was searched.")
            action = "Return to the requester for the PO number, after the vendor is onboarded."
        else:
            message = "The invoice has no PO reference, and no open PO for this vendor fits it."
            action = "Return to the requester for the PO number before release."
        findings.append(Finding("hold", "PO_MISSING", message, action))
        return "No PO reference", findings

    if c.po is None:
        findings.append(Finding("hold", "PO_NOT_FOUND", f"PO {inv.po_number} is not in the PO register.",
                                "Return to the requester to confirm the PO before release."))
        return f"{inv.po_number} is not in the PO register", findings

    po = c.po
    if po.status != "OPEN":
        findings.append(Finding("reject", "PO_CANCELLED", f"PO {po.po_number} is {po.status.lower()} and cannot be invoiced.",
                                "Do not pay. Return the invoice to the vendor."))
        return f"{po.po_number} is {po.status.lower()}", findings

    po_vendor = c.ref.vendors.get(po.vendor_id)
    po_vendor_name = po_vendor["vendor_name"] if po_vendor else po.vendor_id
    if c.vendor is not None:
        mismatch = po.vendor_id != c.vendor["vendor_id"]
        invoice_from = f"{c.vendor['vendor_name']} ({c.vendor['vendor_id']})"
    else:
        mismatch = normalise_name(po_vendor_name) != normalise_name(inv.vendor_name or "")
        invoice_from = f"'{inv.vendor_name}', which is not in the vendor master"
    if mismatch:
        findings.append(Finding(
            mismatch_severity, "PO_VENDOR_MISMATCH",
            f"PO {po.po_number} is issued to {po_vendor_name}, but this invoice is from {invoice_from}.",
            "Treat as a possible misdirected or fraudulent invoice. Do not pay. Escalate to the AP manager."))

    if po.currency != inv.currency:
        findings.append(Finding("hold", "CURRENCY_MISMATCH",
                                f"The invoice is in {inv.currency}, but PO {po.po_number} is in {po.currency}.",
                                "Confirm the FX basis with Treasury before release."))
    return f"{po.po_number} is open, issued to {po_vendor_name}", findings


def _stage_arithmetic(c: Ctx):
    inv = c.inv
    if inv.subtotal is None and inv.total is None:
        raise NotEvaluated("no amounts were read")
    tol = Decimal(str(c.cfg["arithmetic_tolerance_usd"]))
    findings: list[Finding] = []

    for n, line in enumerate(inv.lines, 1):
        if line.quantity is not None and line.unit_price is not None:
            calc = money(line.quantity * line.unit_price)
            if abs(calc - line.amount) > tol:
                findings.append(Finding(
                    "hold", "LINE_MATH",
                    f"Line {n} '{line.description}': {line.quantity} x {fmt(line.unit_price)} = {fmt(calc)}, "
                    f"but the line states {fmt(line.amount)}.",
                    "Ask the vendor to confirm the line calculation before release."))

    if inv.lines:
        line_sum = sum((ln.amount for ln in inv.lines), Decimal("0"))
        if inv.tax_included:
            target, label = inv.total, "total"
        else:
            target, label = inv.subtotal, "subtotal"
        if target is not None and abs(line_sum - target) > tol:
            findings.append(Finding(
                "hold", "LINES_VS_TOTAL",
                f"The line items add to {fmt(line_sum)}, but the {label} states {fmt(target)}.",
                "Ask the vendor which figure is correct."))

    if not inv.tax_included and inv.subtotal is not None and inv.total is not None:
        computed = inv.subtotal + (inv.tax or Decimal("0"))
        if abs(computed - inv.total) > tol:
            findings.append(Finding(
                "hold", "TOTAL_MISMATCH",
                f"Subtotal {fmt(inv.subtotal)} plus tax {fmt(inv.tax)} is {fmt(computed)}, but the invoice total "
                f"states {fmt(inv.total)}. The stated total is not paid as written.",
                "Ask the vendor to reissue with a corrected total."))

    exceptions = sum(1 for f in findings if f.severity == "hold")
    summary = "Line math and totals reconcile" if not exceptions else f"{exceptions} arithmetic exception(s)"
    return summary, findings


def _stage_lines(c: Ctx):
    if c.po is None:
        raise NotEvaluated("no PO matched")
    inv, po = c.inv, c.po
    if not inv.lines:
        return "No line items on the invoice, so it is matched on its total only", [Finding(
            "info", "NO_LINE_ITEMS", "No line items to match. The invoice is matched on its total only.")]
    if not po.lines:
        return "The PO has no line detail, so it is matched on its total only", [Finding(
            "info", "PO_NO_LINES", f"PO {po.po_number} has no line detail to match against.")]

    # The PO is priced net of tax. A tax-inclusive invoice is netted before any comparison, or every line
    # would look overpriced by the tax rate.
    gross_factor = Decimal("1")
    if inv.tax_included:
        if inv.tax_rate_pct is None:
            raise NotEvaluated("the tax rate is not stated, so net prices cannot be compared")
        gross_factor = 1 + inv.tax_rate_pct / 100

    price_tol = Decimal(str(c.cfg["price_tolerance_pct"]))
    min_similarity = c.cfg["line_match_min_similarity"]
    used_qty: dict[int, Decimal] = defaultdict(Decimal)
    used_amt: dict[int, Decimal] = defaultdict(Decimal)
    findings: list[Finding] = []

    for n, line in enumerate(inv.lines, 1):
        net_amount = money(line.amount / gross_factor)
        net_unit = None if line.unit_price is None else line.unit_price / gross_factor
        row = {"line": n, "description": line.description, "quantity": _s(line.quantity),
               "unit_price": _s(None if net_unit is None else money(net_unit)), "amount": _s(net_amount),
               "basis": "net of tax" if inv.tax_included else "as invoiced",
               "po_line": None, "po_description": None, "similarity": 0.0, "status": "",
               "remaining_quantity": None, "remaining_amount": None, "price_variance_pct": None}
        best, score = c.ref.best_line(po, line.description)
        row["similarity"] = round(score, 2)
        if best is None or score < min_similarity:
            row["status"] = "not on PO"
            findings.append(Finding(
                "hold", "LINE_NOT_ON_PO",
                f"Line {n} '{line.description}' does not match any line on {po.po_number} (best match {score:.0%}).",
                "Confirm with the requester whether this line was authorised, or return the invoice for a corrected PO."))
            c.line_matches.append(row)
            continue

        row["po_line"], row["po_description"] = best.line_no, best.description
        billed_qty, billed_amt = c.ref.billed_line(po.po_number, best.line_no)

        if line.quantity is not None and best.quantity is not None:
            remaining = best.quantity - billed_qty - used_qty[best.line_no]
            row["remaining_quantity"] = _s(remaining)
            if line.quantity > remaining:
                row["status"] = "over quantity"
                findings.append(Finding(
                    "hold", "LINE_OVER_QUANTITY",
                    f"Line {n} '{line.description}': {line.quantity} invoiced, but only {max(remaining, Decimal('0'))} "
                    f"remain on PO {po.po_number} line {best.line_no}.",
                    "Confirm the delivered quantity, or request a PO amendment before release."))
                c.line_matches.append(row)
                continue
            used_qty[best.line_no] += line.quantity
            if net_unit is not None and best.unit_price:
                variance = (net_unit - best.unit_price) / best.unit_price * 100
                row["price_variance_pct"] = round(float(variance), 2)
                if abs(variance) > price_tol:
                    row["status"] = "price variance"
                    findings.append(Finding(
                        "hold", "PRICE_VARIANCE",
                        f"Line {n} '{line.description}': unit price {fmt(money(net_unit))} against "
                        f"{fmt(best.unit_price)} on the PO ({variance:+.1f}%), beyond the {price_tol}% tolerance.",
                        "Ask the vendor to explain the price change, or approve a PO amendment."))
                    c.line_matches.append(row)
                    continue
            row["status"] = "matched"
        else:
            # A lump sum or milestone: matched on amount against what remains on the PO line.
            remaining_amt = best.amount - billed_amt - used_amt[best.line_no]
            row["remaining_amount"] = _s(remaining_amt)
            if net_amount > remaining_amt:
                row["status"] = "over amount"
                findings.append(Finding(
                    "hold", "LINE_OVER_AMOUNT",
                    f"Line {n} '{line.description}': {fmt(net_amount)} invoiced, but only "
                    f"{fmt(max(remaining_amt, Decimal('0')))} remains on PO {po.po_number} line {best.line_no}.",
                    "Confirm the milestone or delivery, or request a PO amendment before release."))
                c.line_matches.append(row)
                continue
            used_amt[best.line_no] += net_amount
            row["status"] = "matched"
        c.line_matches.append(row)

    matched = sum(1 for r in c.line_matches if r["status"] == "matched")
    summary = f"{matched} of {len(inv.lines)} lines matched to {po.po_number}"
    return summary, findings


def _stage_balance(c: Ctx):
    if c.po is None:
        raise NotEvaluated("no PO matched")
    if c.inv.subtotal is None:
        raise NotEvaluated("the subtotal was not read")
    po, cfg = c.po, c.cfg
    authorised = po.authorised
    billed_before = c.ref.billed_amount(po.po_number)
    this_invoice = c.inv.subtotal
    cumulative = billed_before + this_invoice
    tol = header_tolerance(authorised, cfg)
    over = cumulative - authorised
    remaining_before = authorised - billed_before
    c.balance = {
        "authorised": authorised, "billed_before": billed_before, "this_invoice": this_invoice,
        "cumulative": cumulative, "remaining_before": remaining_before,
        "remaining_after": authorised - cumulative, "tolerance": tol,
        "excess": over if over > tol else Decimal("0"),
    }
    if over > tol:
        return f"Over the PO by {fmt(over)}", [Finding(
            "hold", "OVER_BILLED",
            f"Invoice exceeds the remaining PO balance by {fmt(over)}. Remaining before this invoice: "
            f"{fmt(remaining_before)}; invoice subtotal {fmt(this_invoice)}; tolerance {fmt(tol)}. "
            "Manual review required.",
            f"AP manager: request a PO amendment or a credit note for {fmt(over)}. "
            "Nothing is released until resolved.")]
    if over >= -tol:
        return f"PO {po.po_number} fully billed within tolerance", [Finding(
            "info", "FULLY_BILLED", f"PO {po.po_number} is fully billed. The variance of {fmt(over)} "
            f"is within the {fmt(tol)} tolerance.")]
    return f"Partial billing, {fmt(authorised - cumulative)} left on PO", [Finding(
        "info", "PARTIAL_BILLING", f"Partial billing against PO {po.po_number}. "
        f"{fmt(authorised - cumulative)} will remain on the PO if this invoice is approved.")]


STAGES = [
    ("Extraction", _stage_extraction),
    ("Duplicate check", _stage_duplicate),
    ("Vendor master", _stage_vendor),
    ("Invoice date", _stage_dates),
    ("PO reference", _stage_po),
    ("Arithmetic", _stage_arithmetic),
    ("Line matching", _stage_lines),
    ("PO balance and tolerance", _stage_balance),
]


def _report(stages: list, c: Ctx) -> ControlReport:
    inv = c.inv
    all_findings = [f for s in stages for f in s.findings]
    rejects = [f for f in all_findings if f.severity == "reject"]
    holds = _by_priority([f for f in all_findings if f.severity == "hold"])
    if rejects:
        decision, lead = "REJECT", rejects[0]
    elif holds:
        decision, lead = "HOLD", holds[0]
    else:
        decision, lead = "APPROVE", None
    headline = lead.message if lead else f"All controls passed. {fmt(inv.total)} is approved for payment."

    total = inv.total
    released = total if decision == "APPROVE" and total is not None else Decimal("0.00")
    amounts = {"total": total, "released": released,
               "at_risk": None if total is None else total - released}

    ordered = rejects + holds
    next_steps = list(dict.fromkeys(f.action for f in ordered if f.action))
    not_evaluated = [s.stage for s in stages if s.status == "skipped" and s.summary.startswith("Not evaluated")]
    return ControlReport(
        decision=decision, headline=headline, stages=stages, next_steps=next_steps,
        line_matches=c.line_matches, balance=c.balance, candidates=c.candidates,
        amounts=amounts, not_evaluated=not_evaluated,
    )


def stream_controls(result: ExtractionResult, ref: Reference, cfg: dict, sha256: str = ""):
    """Runs the stages in order and yields an event as each one starts and finishes, then the final report.

    Events: {"event": "start", "stage"}, {"event": "stage", ...result...}, {"event": "report", "report"}.
    The live view and the audit log both read these events, so what is shown is what ran.
    """
    inv = result.invoice
    c = Ctx(
        result=result, ref=ref, cfg=cfg, sha256=sha256, inv=inv,
        vendor=ref.find_vendor(inv.vendor_name) if inv.vendor_name else None,
        po=ref.pos.get(inv.po_number) if inv.po_number else None,
        ocr_used=any(p.get("source") == "ocr" for p in result.pages),
    )
    stages: list[StageResult] = []
    stopped_by: str | None = None
    for name, fn in STAGES:
        if stopped_by:
            stage = StageResult(name, "skipped", f"Not run: {stopped_by} rejected the invoice")
        else:
            yield {"event": "start", "stage": name}
            try:
                summary, findings = fn(c)
            except NotEvaluated as exc:
                stage = StageResult(name, "skipped", f"Not evaluated: {exc}")
            else:
                for f in findings:
                    f.stage = name
                if any(f.severity == "reject" for f in findings):
                    status, stopped_by = "stopped", name
                elif any(f.severity == "hold" for f in findings):
                    status = "flagged"
                else:
                    status = "passed"
                stage = StageResult(name, status, summary, findings)
        stages.append(stage)
        yield {"event": "stage", "stage": stage.stage, "status": stage.status,
               "summary": stage.summary, "findings": [asdict(f) for f in stage.findings]}
    yield {"event": "report", "report": _report(stages, c)}


def run_controls(result: ExtractionResult, ref: Reference, cfg: dict, sha256: str = "") -> ControlReport:
    report = None
    for event in stream_controls(result, ref, cfg, sha256):
        if event["event"] == "report":
            report = event["report"]
    return report
