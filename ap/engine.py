"""Engine: ingests a batch, decides each invoice in date order against the live ledger, posts approvals,
and enforces the review policy.

Rules the engine enforces, not the UI:
  - Invoices are decided in invoice-date order, so an earlier invoice's posting counts against a later one.
  - Only APPROVE posts. A posted invoice cannot be processed again (re-running a batch is safe).
  - A reviewer's approval re-runs every control at the moment of posting. The ledger may have changed.
  - A correction re-runs every control. A correction never bypasses a check.
  - Arithmetic errors, missing fields, unregistered or blocked vendors and missing POs cannot be approved.
    They must be corrected or routed.
  - Every step, including refused actions, is written to the tamper-evident audit log.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterator

from ap.audit import AuditLog
from ap.config import ROOT, load_config
from ap.controls import ControlReport, run_controls, stream_controls
from ap.extract import LABEL, ExtractionResult, Issue, extract_document, norm_po, parse_date
from ap.reference import Reference, money, reset_ledger
from ap.schemas import ExtractedInvoice

RESOLVABLE = {"AMBIGUOUS_DATE", "CONFLICT", "CURRENCY_ASSUMED", "LOW_CONFIDENCE", "OCR_CONFIDENCE",
              "LLM_FILLED", "LLM_REJECTED"}
MONEY_FIELDS = {"subtotal", "tax", "total"}
CORRECTABLE = {"invoice_number", "invoice_date", "po_number", "vendor_name", "currency", "subtotal", "tax", "total"}
REVIEW_ACTIONS = {"approve_exception", "correct_field", "confirm_po", "reject"}
ROLES = {"ap_clerk", "ap_manager"}


class ReviewError(Exception):
    """A review action the rules do not allow. The message says why, and the refusal is audited."""


@dataclass
class WorkItem:
    id: str
    batch_id: str
    file_name: str
    sha256: str
    stored_file: str
    status: str                      # queued | hold | posted | rejected | rejected_by_review
    invoice_date: str | None
    extraction: dict
    decision: str | None = None
    report: dict | None = None
    posted: dict | None = None
    reviews: list = field(default_factory=list)

    def result(self, cfg: dict) -> ExtractionResult:
        d = self.extraction
        return ExtractionResult(
            invoice=ExtractedInvoice.model_validate(d["invoice"]),
            notes=[Issue(**n) for n in d["notes"]],
            pages=d["pages"], text=d["text"], cfg=cfg, llm=d.get("llm", {}),
        )

    def store(self, result: ExtractionResult) -> None:
        self.extraction = {
            "invoice": result.invoice.model_dump(mode="json"),
            "notes": [asdict(n) for n in result.notes],
            "pages": result.pages,
            "text": result.text,
            "llm": result.llm,
        }
        self.invoice_date = result.invoice.invoice_date.isoformat() if result.invoice.invoice_date else None


def _s(value) -> str | None:
    return None if value is None else str(value)


class Engine:
    def __init__(self, root: Path | str = ROOT, cfg: dict | None = None,
                 use_llm: bool = False, call_model=None):
        self.root = Path(root)
        self.cfg = cfg or load_config(self.root / "config" / "rules.json")
        self.data_dir = self.root / "data"
        self.items_dir = self.root / "runs" / "store" / "items"
        self.files_dir = self.root / "runs" / "store" / "files"
        self.items_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(self.root / "runs" / "audit.jsonl")
        self.use_llm = use_llm
        self.call_model = call_model
        self.ref = Reference(self.data_dir)

    # ---- storage -----------------------------------------------------------
    def _save(self, item: WorkItem) -> None:
        (self.items_dir / f"{item.id}.json").write_text(json.dumps(asdict(item), indent=2, default=str),
                                                        encoding="utf-8")

    def _load(self, item_id: str) -> WorkItem:
        path = self.items_dir / f"{item_id}.json"
        if not path.exists():
            raise ReviewError(f"There is no invoice with id {item_id}")
        return WorkItem(**json.loads(path.read_text(encoding="utf-8")))

    def items(self, batch_id: str | None = None) -> list[WorkItem]:
        out = [WorkItem(**json.loads(p.read_text(encoding="utf-8"))) for p in sorted(self.items_dir.glob("*.json"))]
        return [i for i in out if batch_id is None or i.batch_id == batch_id]

    # ---- 1. ingest -----------------------------------------------------------
    def ingest_stream(self, paths, actor: str = "system") -> Iterator[dict]:
        """Reads each file and yields an event per file, so the upload screen can show each one being read."""
        batch_id = f"B{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4].upper()}"
        paths = [Path(p) for p in paths]
        yield {"event": "batch", "batch_id": batch_id, "files": [p.name for p in paths]}
        self.audit.append("batch_started", actor, None, {"batch_id": batch_id, "files": [p.name for p in paths]})
        for n, path in enumerate(paths, 1):
            item_id = f"{batch_id}-{n:03d}"
            yield {"event": "start", "item_id": item_id, "file": path.name}
            data = path.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            stored = self.files_dir / f"{item_id}.pdf"
            stored.write_bytes(data)
            result = extract_document(stored, self.cfg, use_llm=self.use_llm, call_model=self.call_model)
            item = WorkItem(id=item_id, batch_id=batch_id, file_name=path.name, sha256=sha,
                            stored_file=str(stored.relative_to(self.root)), status="queued",
                            invoice_date=None, extraction={})
            item.store(result)
            self._save(item)
            inv = result.invoice
            codes = sorted({i.code for i in result.issues()})
            self.audit.append("ingested", actor, item_id, {"file": path.name, "sha256": sha,
                                                           "pages": len(result.pages)})
            self.audit.append("extracted", actor, item_id, {
                "vendor": inv.vendor_name, "invoice_number": inv.invoice_number,
                "po_number": inv.po_number, "total": _s(inv.total), "issues": codes,
                "ai_fill": result.llm.get("status") if result.llm else None,
            })
            yield {"event": "ingested", "item_id": item_id, "file": path.name, "pages": len(result.pages),
                   "pages_detail": result.pages, "vendor": inv.vendor_name, "invoice_number": inv.invoice_number,
                   "po_number": inv.po_number, "total": _s(inv.total), "issues": codes,
                   "issue_detail": [{"severity": i.severity, "code": i.code, "message": i.message}
                                    for i in result.issues()],
                   "status": "queued"}

    def ingest(self, paths, actor: str = "system") -> str:
        batch_id = None
        for event in self.ingest_stream(paths, actor):
            if event["event"] == "batch":
                batch_id = event["batch_id"]
        return batch_id

    # ---- 2. decide -----------------------------------------------------------
    def process(self, batch_id: str, actor: str = "system") -> Iterator[dict]:
        """Decides every queued invoice in the batch, in invoice-date order. Yields an event per stage as it runs."""
        items = [i for i in self.items(batch_id) if i.status == "queued"]
        items.sort(key=lambda i: (i.invoice_date or "9999-12-31", i.file_name, i.id))
        self.audit.append("batch_processing", actor, None,
                          {"batch_id": batch_id, "order": [i.id for i in items]})
        for item in items:
            yield {"event": "start", "item_id": item.id, "file": item.file_name}
            report = None
            for ev in stream_controls(item.result(self.cfg), self.ref, self.cfg, item.sha256):
                if ev["event"] == "stage":
                    yield {"event": "stage", "item_id": item.id, "file": item.file_name, "stage": ev["stage"],
                           "status": ev["status"], "summary": ev["summary"], "findings": ev["findings"]}
                elif ev["event"] == "report":
                    report = ev["report"]
            self._apply(item, report, actor, via="batch")
            yield {"event": "decided", "item_id": item.id, "file": item.file_name,
                   "decision": report.decision, "headline": report.headline,
                   "released": str(report.amounts["released"]), "status": item.status}

    def _apply(self, item: WorkItem, report: ControlReport, actor: str, via: str) -> None:
        item.report = report.to_dict()
        item.decision = report.decision
        self.audit.append("decided", actor, item.id, {
            "decision": report.decision, "headline": report.headline, "via": via,
            "released": str(report.amounts["released"]), "at_risk": _s(report.amounts["at_risk"]),
            "hold_codes": sorted({f.code for f in report.findings if f.severity == "hold"}),
            "reject_codes": sorted({f.code for f in report.findings if f.severity == "reject"}),
        })
        if report.decision == "APPROVE":
            self._post(item, report, actor, via=via, override=None)
        else:
            item.status = "hold" if report.decision == "HOLD" else "rejected"
        self._save(item)

    def _post(self, item: WorkItem, report: ControlReport, actor: str, via: str, override: dict | None) -> None:
        inv = item.result(self.cfg).invoice
        vendor = self.ref.find_vendor(inv.vendor_name)
        header = {
            "invoice_number": inv.invoice_number, "vendor_id": vendor["vendor_id"],
            "po_number": inv.po_number, "invoice_date": inv.invoice_date.isoformat(),
            "currency": inv.currency, "subtotal": str(inv.subtotal), "tax": str(inv.tax or 0),
            "total": str(inv.total), "file_sha256": item.sha256, "batch_id": item.batch_id,
            "posted_at": datetime.now().isoformat(timespec="seconds"), "posted_by": actor,
        }
        lines = [{"invoice_number": inv.invoice_number, "po_number": inv.po_number,
                  "po_line_no": str(m["po_line"]) if m["po_line"] else "",
                  "quantity": m["quantity"] or "", "amount": m["amount"]}
                 for m in report.line_matches]
        self.ref.post(header, lines)
        item.status = "posted"
        item.posted = {"at": header["posted_at"], "by": actor, "via": via, "override": override}
        self.audit.append("posted", actor, item.id, {"ledger_header": header, "ledger_lines": lines,
                                                     "via": via, "override": override})

    # ---- 3. review -----------------------------------------------------------
    def overridable(self, role: str) -> set[str]:
        policy = self.cfg["review_policy"]
        if role == "ap_clerk":
            return set(policy["ap_clerk"])
        if role == "ap_manager":
            return set(policy["ap_clerk"]) | set(policy["ap_manager_additional"])
        return set()

    def _refuse(self, item: WorkItem, actor: str, role: str, action: str, why: str):
        self.audit.append("review_refused", actor, item.id, {"action": action, "role": role, "why": why})
        raise ReviewError(why)

    def review(self, item_id: str, action: str, actor: str, role: str, reason: str = "",
               field: str | None = None, value: str | None = None) -> dict:
        item = self._load(item_id)
        if action not in REVIEW_ACTIONS:
            self._refuse(item, actor, role, action, f"'{action}' is not a review action")
        if role not in ROLES:
            self._refuse(item, actor, role, action, f"'{role}' is not a recognised role")
        if item.status != "hold":
            self._refuse(item, actor, role, action, f"the invoice is {item.status}, so it cannot be reviewed")
        if not reason.strip():
            self._refuse(item, actor, role, action, "a reason is required for every review action")

        if action == "approve_exception":
            return self._approve_exception(item, actor, role, reason)
        if action == "reject":
            item.status = "rejected_by_review"
            item.reviews.append({"action": action, "actor": actor, "role": role, "reason": reason,
                                 "at": datetime.now().isoformat(timespec="seconds")})
            self._save(item)
            self.audit.append("reviewer_action", actor, item.id, {"action": action, "role": role, "reason": reason})
            return {"item_id": item.id, "status": item.status, "decision": None, "headline": "Rejected by reviewer"}

        target = "po_number" if action == "confirm_po" else field
        if target is None or target not in CORRECTABLE:
            self._refuse(item, actor, role, action, f"'{target}' cannot be corrected")
        before, after = self._correct(item, target, value, actor, role, reason, action_label=action)
        report = run_controls(item.result(self.cfg), self.ref, self.cfg, item.sha256)
        return self._after_review(item, report, actor, role, action, reason, before, after)

    def _approve_exception(self, item: WorkItem, actor: str, role: str, reason: str) -> dict:
        report = run_controls(item.result(self.cfg), self.ref, self.cfg, item.sha256)
        if report.decision == "REJECT":
            self._refuse(item, actor, role, "approve_exception",
                         f"The invoice is now rejected, so it cannot be approved: {report.headline}")
        holds = sorted({f.code for f in report.findings if f.severity == "hold"})
        allowed = self.overridable(role)
        blocked = [c for c in holds if c not in allowed]
        if blocked:
            self._refuse(item, actor, role, "approve_exception",
                         f"A {role.replace('_', ' ')} cannot approve {', '.join(blocked)}. "
                         "Correct the field, confirm the PO, or escalate.")
        override = {"codes": holds, "role": role, "by": actor, "reason": reason,
                    "headline": report.headline} if holds else None
        item.reviews.append({"action": "approve_exception", "actor": actor, "role": role, "reason": reason,
                             "codes": holds, "at": datetime.now().isoformat(timespec="seconds")})
        item.report = report.to_dict()
        item.decision = "APPROVE"
        self.audit.append("reviewer_action", actor, item.id, {
            "action": "approve_exception", "role": role, "reason": reason, "overridden_codes": holds})
        self._post(item, report, actor, via="review_exception", override=override)
        self._save(item)
        return {"item_id": item.id, "status": item.status, "decision": "APPROVE",
                "headline": f"Approved by {role.replace('_', ' ')} with {len(holds)} exception(s) overridden"}

    def _correct(self, item: WorkItem, field_name: str, value, actor: str, role: str, reason: str,
                 action_label: str = "correct_field"):
        try:
            new = self._parse_value(field_name, value)
        except ReviewError as exc:
            self._refuse(item, actor, role, action_label, str(exc))
        result = item.result(self.cfg)
        before = getattr(result.invoice, field_name)
        setattr(result.invoice, field_name, new)
        result.invoice.confidence[field_name] = 1.0
        result.invoice.source[field_name] = "reviewer"
        result.notes = [n for n in result.notes if not (n.field == field_name and n.code in RESOLVABLE)]
        result.notes.append(Issue(field_name, "REVIEWER_CORRECTED", "info",
                                  f"{LABEL[field_name]} corrected from {before} to {new} by {actor} ({role}): {reason}"))
        item.store(result)
        self._save(item)
        before_text, after_text = _s(before), _s(new)
        self.audit.append("reviewer_action", actor, item.id, {
            "action": action_label, "field": field_name, "before": before_text, "after": after_text,
            "role": role, "reason": reason})
        return before_text, after_text

    def _after_review(self, item, report, actor, role, action, reason, before, after) -> dict:
        item.reviews.append({"action": action, "actor": actor, "role": role, "reason": reason,
                             "field": "po_number" if action == "confirm_po" else None,
                             "before": before, "after": after,
                             "at": datetime.now().isoformat(timespec="seconds")})
        item.report = report.to_dict()
        item.decision = report.decision
        self.audit.append("rechecked", actor, item.id, {"decision": report.decision, "headline": report.headline})
        if report.decision == "APPROVE":
            self._post(item, report, actor, via="review", override=None)
        elif report.decision == "REJECT":
            item.status = "rejected"
        self._save(item)
        return {"item_id": item.id, "status": item.status, "decision": report.decision,
                "headline": report.headline}

    @staticmethod
    def _parse_value(field_name: str, value):
        if value is None or not str(value).strip():
            raise ReviewError(f"A value is needed for {LABEL[field_name]}")
        text = str(value).strip()
        if field_name == "invoice_date":
            parsed, _ = parse_date(text, "MDY")
            if parsed is None:
                raise ReviewError(f"'{text}' is not a readable date. Use YYYY-MM-DD.")
            return parsed
        if field_name in MONEY_FIELDS:
            try:
                return money(text.replace(",", "").replace("$", ""))
            except InvalidOperation:
                raise ReviewError(f"'{text}' is not an amount")
        if field_name == "po_number":
            return norm_po(text)
        if field_name == "invoice_number":
            return text.upper()
        return text

    # ---- reporting -------------------------------------------------------------
    def summary(self, batch_id: str | None = None) -> dict:
        items = self.items(batch_id)
        counts = Counter(i.status for i in items)
        released = sum((Decimal(i.report["amounts"]["released"]) for i in items if i.report), Decimal("0"))
        held = sum((Decimal(i.report["amounts"]["at_risk"]) for i in items
                    if i.report and i.report["amounts"]["at_risk"] is not None and i.status == "hold"), Decimal("0"))
        return {"invoices": len(items), "posted": counts.get("posted", 0), "hold": counts.get("hold", 0),
                "rejected": counts.get("rejected", 0) + counts.get("rejected_by_review", 0),
                "queued": counts.get("queued", 0), "released": str(released), "held": str(held)}

    def batches(self) -> list[str]:
        return sorted({i.batch_id for i in self.items()}, reverse=True)

    def verify_audit(self):
        return self.audit.verify()

    # ---- reset ---------------------------------------------------------------
    def reset(self, actor: str = "system") -> Path | None:
        """Restores the seed ledger and clears the work queue. The audit log is archived, never deleted."""
        archived = None
        if self.audit.path.exists():
            archived = self.audit.path.with_name(f"audit-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
            shutil.move(str(self.audit.path), str(archived))
        shutil.rmtree(self.items_dir, ignore_errors=True)
        shutil.rmtree(self.files_dir, ignore_errors=True)
        self.items_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        reset_ledger(self.data_dir)
        self.ref = Reference(self.data_dir)
        self.audit.append("reset", actor, None, {"archived_audit": archived.name if archived else None})
        return archived
