"""Invoice decisions: the accounts payable workspace.

Four sections, in the order work moves through them:
  1 Upload              read a batch of PDFs and see every file being read
  2 Processing          decide the batch in invoice-date order, watching each stage run
  3 Decisions           approved, held and rejected, with reasons; the reviewer queue
  4 Audit history       every event, the tamper check, and an export

Design: a ledger, not a dashboard. Ruled sections, dense tables with right-aligned figures, and muted ink
colours that mean decisions. The one distinctive element is the PO balance bar: billed before, this invoice,
and any overrun, drawn to scale.

Run with:  streamlit run app.py
Set AP_ROOT to point the workspace at another copy of the project.
"""

from __future__ import annotations

import html
import os
import time
import uuid
from pathlib import Path

import pandas as pd
import streamlit as st

from ap.config import ROOT, load_config
from ap.engine import CORRECTABLE, Engine, ReviewError
from ap.extract import LABEL

PROJECT = Path(os.environ.get("AP_ROOT", ROOT))
SAMPLES = ROOT / "samples"
DEMO_FILES = ["INV-001_northwind_valid.pdf", "INV-007_summit_scanned.pdf", "INV-009_maple_tax_included.pdf",
              "INV-008_cobalt_no_po.pdf", "INV-002_northwind_duplicate.pdf"]

# Palette: paper, ink, and three decision colours that are muted enough to sit in a ledger.
PAPER, INK, RULE, MUTED = "#F4F5F1", "#1D2B36", "#D2D8D2", "#5B6770"
APPROVE, HOLD, REJECT, FOCUS = "#2E6A4F", "#9A6417", "#9B3A2E", "#2D5F86"
DECISION_COLOR = {"APPROVE": APPROVE, "HOLD": HOLD, "REJECT": REJECT}
DECISION_WORD = {"APPROVE": "Approved", "HOLD": "Held", "REJECT": "Rejected"}
STATUS_WORD = {"queued": "Waiting to be decided", "posted": "Posted to ledger", "hold": "Held for review",
               "rejected": "Rejected", "rejected_by_review": "Rejected by reviewer"}
STAGE_MARK = {"passed": "✓", "flagged": "!", "stopped": "✕", "skipped": "–"}
EVENT_WORD = {"batch_started": "Batch received", "ingested": "File read", "extracted": "Fields extracted",
              "batch_processing": "Decisions started", "decided": "Decision", "posted": "Posted to ledger",
              "reviewer_action": "Reviewer action", "rechecked": "Controls re-run",
              "review_refused": "Action refused", "reset": "Demo reset"}
FIELD_ORDER = ["vendor_name", "invoice_number", "invoice_date", "po_number", "currency", "subtotal", "tax", "total"]

st.set_page_config(page_title="Invoice decisions", layout="wide")

st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Serif:wght@500;600&display=swap');
.stApp {{ background: {PAPER}; }}
html, body, .stApp, .stMarkdown, p, label, td, th {{ font-family: 'IBM Plex Sans', system-ui, sans-serif; color: {INK}; }}
h1, h2, h3 {{ font-family: 'IBM Plex Serif', Georgia, serif; font-weight: 600; color: {INK}; letter-spacing: -0.01em; }}
h1 {{ font-size: 2.1rem; margin-bottom: 0.1rem; }}
[data-testid="stMetricValue"] {{ font-variant-numeric: tabular-nums; color: {INK}; }}
[data-testid="stMetricLabel"] {{ color: {MUTED}; }}
[data-testid="stTabs"] button[role="tab"] {{ font-size: 1rem; }}
.verdict {{ border-left: 4px solid; padding: 0.35rem 0 0.35rem 0.9rem; margin: 0.4rem 0 0.9rem; }}
.verdict .word {{ font-family: 'IBM Plex Serif', Georgia, serif; font-size: 1.2rem; font-weight: 600; }}
.bar {{ display: flex; height: 0.9rem; background: {RULE}; margin: 0.35rem 0 0.4rem; }}
.bar span {{ display: block; height: 100%; }}
.legend {{ color: {MUTED}; font-size: 0.9rem; font-variant-numeric: tabular-nums; }}
.stage-line {{ margin: 0.1rem 0; }}
.finding {{ color: {MUTED}; font-size: 0.92rem; margin: 0 0 0.15rem 1.4rem; }}
:focus-visible {{ outline: 2px solid {FOCUS}; outline-offset: 2px; }}
@media (prefers-reduced-motion: reduce) {{ *, *::before, *::after {{ transition: none !important; animation: none !important; }} }}
</style>
""", unsafe_allow_html=True)


# ---- helpers -------------------------------------------------------------------

def md(text) -> str:
    """Escapes dollar signs so Streamlit does not read a pair of them as maths."""
    return str(text).replace("$", r"\$")


def esc(text) -> str:
    """For raw HTML: escapes markup and writes dollar signs as entities."""
    return html.escape(str(text)).replace("$", "&#36;")


def money(value) -> str:
    if value in (None, ""):
        return "–"
    v = float(value)
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def num(value):
    return None if value in (None, "") else float(value)


def make_engine() -> Engine:
    return Engine(root=PROJECT, use_llm=st.session_state.get("use_llm", False))


def actor_and_role() -> tuple[str, str]:
    name = (st.session_state.get("actor") or "").strip() or "Reviewer"
    return name, st.session_state.get("role", "ap_clerk")


def verdict(decision: str, text: str) -> None:
    color = DECISION_COLOR[decision]
    st.markdown(
        f'<div class="verdict" style="border-color:{color}">'
        f'<div class="word" style="color:{color}">{esc(DECISION_WORD[decision])}</div>'
        f'<div>{esc(text)}</div></div>', unsafe_allow_html=True)


def po_bar(balance: dict) -> str:
    """The ledger strip: billed before (grey), this invoice (blue), and any overrun (red), drawn to scale."""
    auth = float(balance["authorised"])
    before = float(balance["billed_before"])
    this = float(balance["this_invoice"])
    scale = max(auth, before + this, 1.0)
    w_before = before / scale * 100
    w_this = max(min(this, auth - before), 0.0) / scale * 100
    w_over = max(before + this - auth, 0.0) / scale * 100
    return (f'<div class="bar">'
            f'<span style="width:{w_before:.3f}%;background:{MUTED}"></span>'
            f'<span style="width:{w_this:.3f}%;background:{FOCUS}"></span>'
            f'<span style="width:{w_over:.3f}%;background:{REJECT}"></span></div>')


def stage_markdown(stage_name: str, status: str, summary: str, findings: list) -> str:
    lines = [f"{STAGE_MARK.get(status, '·')} **{stage_name}**: {md(summary)}"]
    for f in findings:
        lines.append(f"&nbsp;&nbsp;&nbsp;&nbsp;{f['severity']}: {md(f['message'])}")
    return "  \n".join(lines)


def item_status(item) -> str:
    return STATUS_WORD.get(item.status, item.status)


def flash(kind: str, text: str) -> None:
    st.session_state.setdefault("flash", []).append((kind, text))


def show_flash() -> None:
    for kind, text in st.session_state.pop("flash", []):
        {"success": st.success, "error": st.error, "info": st.info}[kind](md(text))


def check_count(item) -> int:
    return sum(1 for i in item.result(cfg).issues() if i.severity != "info")


# ---- sidebar -------------------------------------------------------------------

cfg = load_config(PROJECT / "config" / "rules.json")
has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))

with st.sidebar:
    st.markdown("### Reviewing as")
    st.text_input("Name", key="actor", placeholder="Your name", help="Recorded against every action you take.")
    st.radio("Role", ["ap_clerk", "ap_manager"], key="role", horizontal=True,
             format_func=lambda r: "AP clerk" if r == "ap_clerk" else "AP manager")
    st.caption("A clerk can clear data-quality holds. A manager can also approve price, quantity and "
               "over-billing exceptions. Arithmetic errors and missing or unregistered vendor details must be "
               "corrected, never approved.")
    st.divider()
    st.markdown("### Pace")
    st.slider("Pause between stages (seconds)", 0.0, 1.5, 0.5, 0.1, key="pause",
                      help="Slows the on-screen view only. The controls run at full speed.")
    st.checkbox("Use AI to fill gaps", key="use_llm", value=False, disabled=not has_key,
                help="Fills only fields the rules cannot read, and only values it can find on the page. "
                     "Every field it fills goes to review." if has_key else
                     "Off: no ANTHROPIC_API_KEY is set on this machine.")
    st.divider()
    st.markdown("### Reset")
    confirm = st.checkbox("Clear the ledger and the queue")
    if st.button("Reset demo data", disabled=not confirm, help="The audit log is archived, never deleted."):
        make_engine().reset(actor=actor_and_role()[0])
        st.session_state.clear()
        st.rerun()


# ---- header --------------------------------------------------------------------

st.title("Invoice decisions")
st.caption("Each invoice is read, checked against its PO and the ledger, then approved, held, or rejected. "
           "Every step is recorded.")

tab_upload, tab_process, tab_decide, tab_audit = st.tabs(
    ["Upload", "Processing", "Decisions", "Audit history"])


# ---- 1 Upload ------------------------------------------------------------------

def run_ingest(paths: list[Path]) -> None:
    eng = make_engine()
    actor, _ = actor_and_role()
    total = len(paths)
    done = 0
    box = st.status("Reading invoices", expanded=True)
    bar = st.progress(0.0)
    for event in eng.ingest_stream(paths, actor=actor):
        if event["event"] == "batch":
            st.session_state["batch"] = event["batch_id"]
            box.write(f"Batch {event['batch_id']}, {total} file(s)")
        elif event["event"] == "start":
            box.write(f"Reading {event['file']}")
        elif event["event"] == "ingested":
            done += 1
            bar.progress(done / total)
            box.write(f"{event['file']}: {event['pages']} page(s), vendor "
                      f"{md(event['vendor'] or 'not read')}, invoice {event['invoice_number'] or 'not read'}, "
                      f"{len([i for i in event['issue_detail'] if i['severity'] != 'info'])} check(s) at read")
            time.sleep(st.session_state.get("pause", 0.0))
    box.update(label=f"Read {done} invoice(s). Go to Processing to decide them.", state="complete")


def item_table(items) -> pd.DataFrame:
    rows = []
    for it in items:
        ext = it.extraction["invoice"]
        rows.append({
            "File": it.file_name,
            "Pages": len(it.extraction["pages"]),
            "Vendor": ext.get("vendor_name") or "Not read",
            "Invoice": ext.get("invoice_number") or "Not read",
            "PO": ext.get("po_number") or "Not read",
            "Total": num(ext.get("total")),
            "Checks at read": check_count(it),
            "Status": item_status(it),
        })
    return pd.DataFrame(rows)


with tab_upload:
    st.subheader("Upload a batch")
    st.write("PDF invoices, machine-readable or scanned. Each file is read once, and the original is kept "
             "so it can be opened during review.")
    uploads = st.file_uploader("Invoices", type=["pdf"], accept_multiple_files=True,
                               label_visibility="collapsed")
    if uploads and st.button("Read uploaded invoices", type="primary"):
        folder = PROJECT / "runs" / "uploads"
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for f in uploads:
            dest = folder / f"{uuid.uuid4().hex[:8]}-{f.name}"
            dest.write_bytes(f.getvalue())
            paths.append(dest)
        run_ingest(paths)

    st.markdown("Or start from the samples.")
    c1, c2 = st.columns(2)
    if c1.button("Load the five-invoice demo", help="Standard, scanned, tax-included, missing PO, duplicate."):
        run_ingest([SAMPLES / f for f in DEMO_FILES])
    if c2.button("Load all fifteen samples", help="Every scenario in the brief, the split chain and two extras."):
        run_ingest(sorted(SAMPLES.glob("*.pdf")))

    eng = make_engine()
    batches = eng.batches()
    if batches:
        st.markdown("#### Read so far")
        latest = st.session_state.get("batch", batches[0])
        st.caption(f"Latest batch {latest}")
        st.dataframe(item_table(eng.items(latest)), hide_index=True, column_config={
            "Total": st.column_config.NumberColumn("Total", format="$%.2f")})


# ---- 2 Processing --------------------------------------------------------------

def run_decisions(batch_id: str) -> None:
    eng = make_engine()
    actor, _ = actor_and_role()
    queued = [i for i in eng.items(batch_id) if i.status == "queued"]
    total = len(queued)
    done = 0
    boxes: dict = {}
    bar = st.progress(0.0, text=f"0 of {total} decided")
    for event in eng.process(batch_id, actor=actor):
        if event["event"] == "start":
            boxes[event["item_id"]] = st.status(f"{event['file']}: running controls", expanded=True)
        elif event["event"] == "stage":
            box = boxes.get(event["item_id"])
            if box is not None:
                box.write(stage_markdown(event["stage"], event["status"], event["summary"], event["findings"]))
            time.sleep(pause_value())
        elif event["event"] == "decided":
            done += 1
            box = boxes.get(event["item_id"])
            label = f"{event['file']}: {DECISION_WORD[event['decision']]}"
            if box is not None:
                box.update(label=label, state="error" if event["decision"] == "REJECT" else "complete")
            bar.progress(done / total, text=f"{done} of {total} decided")
    bar.empty()


def pause_value() -> float:
    return st.session_state.get("pause", 0.0)


def approval_reason(item) -> str:
    override = (item.posted or {}).get("override")
    if override:
        return (f"Approved as an exception by {override['role'].replace('_', ' ')}: {override['reason']}")
    return item.report["headline"]


def results_table(items) -> pd.DataFrame:
    rows = []
    for it in items:
        ext = it.extraction["invoice"]
        decided = it.report is not None
        rows.append({
            "File": it.file_name,
            "Vendor": ext.get("vendor_name") or "Not read",
            "Invoice": ext.get("invoice_number") or "Not read",
            "PO": ext.get("po_number") or "–",
            "Total": num(ext.get("total")),
            "Decision": DECISION_WORD[it.decision] if decided else "Waiting",
            "Reason": it.report["headline"] if decided else "",
        })
    return pd.DataFrame(rows)


def field_table(item) -> pd.DataFrame:
    ext = item.extraction["invoice"]
    rows = []
    for name in FIELD_ORDER:
        value = ext.get(name)
        conf = ext.get("confidence", {}).get(name)
        src = ext.get("source", {}).get(name)
        shown = money(value) if name in {"subtotal", "tax", "total"} and value is not None else (value or "Not read")
        rows.append({"Field": LABEL[name], "Value": str(shown),
                     "Read from": src or "–",
                     "Confidence": f"{conf:.0%}" if conf is not None else "–"})
    return pd.DataFrame(rows)


def line_table(report: dict) -> pd.DataFrame:
    rows = []
    for m in report.get("line_matches", []):
        rows.append({
            "Line": m["line"], "Description": m["description"],
            "Qty": num(m["quantity"]), "Unit price": num(m["unit_price"]), "Amount": num(m["amount"]),
            "PO line": m["po_line"] or "–", "Match": f"{m['similarity']:.0%}", "Status": m["status"],
        })
    return pd.DataFrame(rows)


with tab_process:
    eng = make_engine()
    batches = eng.batches()
    if not batches:
        st.info("Nothing to process yet. Read a batch in Upload first.")
    else:
        batch_id = st.selectbox("Batch", batches, index=0, key="process_batch")
        items = eng.items(batch_id)
        queued = [i for i in items if i.status == "queued"]
        head, action = st.columns([3, 1])
        head.markdown(f"**{len(items)} invoice(s)**, {len(queued)} waiting. Invoices are decided in invoice-date "
                      "order, so an earlier invoice counts against a later one on the same PO.")
        if action.button("Run decisions", type="primary", disabled=not queued):
            run_decisions(batch_id)
            st.rerun()

        if any(i.report for i in items):
            st.markdown("#### Results")
            st.dataframe(results_table(items), hide_index=True, column_config={
                "Total": st.column_config.NumberColumn("Total", format="$%.2f")})

            decided = [i for i in items if i.report]
            pick = st.selectbox("Inspect an invoice", [i.id for i in decided],
                                format_func=lambda iid: next(i.file_name for i in items if i.id == iid))
            item = next(i for i in items if i.id == pick)
            rep = item.report
            if item.status == "rejected_by_review":
                verdict("REJECT", "Closed by the reviewer without payment. " + rep["headline"])
            else:
                verdict(item.decision, rep["headline"])

            left, right = st.columns([3, 2])
            with left:
                st.markdown("#### Extracted fields")
                st.dataframe(field_table(item), hide_index=True)
                st.markdown("#### Lines against the PO")
                if rep["line_matches"]:
                    st.dataframe(line_table(rep), hide_index=True)
                else:
                    st.caption("No line items to match on this invoice.")
            with right:
                st.markdown("#### Pages read")
                st.dataframe(pd.DataFrame([{"Page": p["number"],
                                            "Read by": "text layer" if p["source"] == "text" else p["source"],
                                            "Word confidence": f"{p['confidence']:.0%}"}
                                           for p in item.extraction["pages"]]), hide_index=True)
                if rep.get("balance"):
                    bal = rep["balance"]
                    st.markdown("#### PO balance")
                    st.markdown(f"PO **{item.extraction['invoice'].get('po_number')}**")
                    st.markdown(po_bar(bal), unsafe_allow_html=True)
                    st.markdown(
                        f"<div class='legend'>Billed before {esc(money(bal['billed_before']))}. This invoice "
                        f"{esc(money(bal['this_invoice']))}. Authorised {esc(money(bal['authorised']))}. "
                        f"Left after this invoice {esc(money(bal['remaining_after']))}.</div>",
                        unsafe_allow_html=True)
                if rep.get("candidates"):
                    st.markdown("#### Likely POs")
                    st.dataframe(pd.DataFrame(rep["candidates"])[["po_number", "score", "reason"]],
                                 hide_index=True)

            st.markdown("#### Checks, stage by stage")
            for stage in rep["stages"]:
                st.markdown(stage_markdown(stage["stage"], stage["status"], stage["summary"],
                                           stage["findings"]), unsafe_allow_html=True)
            if rep["next_steps"]:
                st.markdown("#### Next steps")
                for step in rep["next_steps"]:
                    st.markdown(f"- {md(step)}")


# ---- 3 Decisions ---------------------------------------------------------------

def run_review(item_id: str, action: str, **kwargs) -> None:
    actor, role = actor_and_role()
    name = next(i.file_name for i in make_engine().items() if i.id == item_id)
    try:
        result = make_engine().review(item_id, action, actor=actor, role=role, **kwargs)
        flash("success", f"{name}: {result['headline']}")
    except ReviewError as exc:
        flash("error", f"{name}: {exc}")
    st.rerun()


def review_forms(item, eng: Engine, role: str) -> None:
    rep = item.report
    codes = sorted({f["code"] for f in rep["findings"] if f["severity"] == "hold"})
    allowed = eng.overridable(role)
    can_approve = [c for c in codes if c in allowed]
    left, right = st.columns(2)

    with left:
        with st.form(f"approve-{item.id}"):
            st.markdown("**Approve exception**")
            st.caption("Can be approved by your role: " + (", ".join(can_approve) or "none of these holds")
                       + ". Everything else must be corrected or routed.")
            reason = st.text_area("Reason", key=f"approve-reason-{item.id}",
                                  placeholder="What you checked, and why it is acceptable.")
            if st.form_submit_button("Approve exception", disabled=not can_approve):
                run_review(item.id, "approve_exception", reason=reason)

        with st.form(f"correct-{item.id}"):
            st.markdown("**Correct a field**")
            st.caption("The controls run again on the corrected value. A correction never skips a check.")
            field_name = st.selectbox("Field", sorted(CORRECTABLE), key=f"field-{item.id}",
                                      format_func=lambda f: LABEL.get(f, f))
            value = st.text_input("Corrected value", key=f"value-{item.id}",
                                  placeholder="For dates, use YYYY-MM-DD.")
            reason = st.text_area("Reason", key=f"correct-reason-{item.id}",
                                  placeholder="Where the correct value came from.")
            if st.form_submit_button("Correct field"):
                run_review(item.id, "correct_field", reason=reason, field=field_name, value=value)

    with right:
        cands = rep.get("candidates") or []
        with st.form(f"confirm-{item.id}"):
            st.markdown("**Confirm a PO**")
            if cands:
                st.caption("Choose the PO the requester confirmed. The match is then re-run.")
                chosen = st.selectbox("PO", [c["po_number"] for c in cands], key=f"po-{item.id}")
                reason = st.text_area("Reason", key=f"po-reason-{item.id}",
                                      placeholder="How the PO was confirmed, for example by email.")
                if st.form_submit_button("Confirm PO"):
                    run_review(item.id, "confirm_po", reason=reason, value=chosen)
            else:
                st.caption("No likely PO was found. Enter the PO under Correct a field.")
                st.form_submit_button("Confirm PO", disabled=True)

        with st.form(f"reject-{item.id}"):
            st.markdown("**Reject invoice**")
            st.caption("Closes the invoice without payment. It cannot be reopened in this workspace.")
            reason = st.text_area("Reason", key=f"reject-reason-{item.id}",
                                  placeholder="Why this invoice should not be paid.")
            if st.form_submit_button("Reject invoice"):
                run_review(item.id, "reject", reason=reason)


with tab_decide:
    show_flash()
    eng = make_engine()
    actor, role = actor_and_role()
    options = ["All batches"] + eng.batches()
    scope = st.selectbox("Scope", options, index=0, key="decide_scope")
    batch_filter = None if scope == "All batches" else scope
    items = eng.items(batch_filter)

    if not items:
        st.info("No decisions yet. Process a batch first.")
    else:
        approved = [i for i in items if i.status == "posted"]
        held = [i for i in items if i.status == "hold"]
        rejected = [i for i in items if i.status in ("rejected", "rejected_by_review")]
        released = sum(float(i.report["amounts"]["released"]) for i in approved if i.report)
        at_risk = sum(float(i.report["amounts"]["at_risk"]) for i in held
                      if i.report and i.report["amounts"]["at_risk"] is not None)
        rejected_value = sum(float(i.report["amounts"]["total"] or 0) for i in rejected if i.report)

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Approved", len(approved), help="Posted to the ledger.")
        k2.metric("Released", money(released))
        k3.metric("Held", len(held), help="Waiting for a person. The amount is what is at risk.")
        k4.metric("Held amount", money(at_risk))
        st.caption(f"Rejected: {len(rejected)} invoice(s), {money(rejected_value)}. Rejected invoices are not paid.")

        st.markdown("#### Approved")
        if approved:
            st.dataframe(pd.DataFrame([{"File": i.file_name,
                                        "Posted via": (i.posted or {}).get("via", "").replace("_", " "),
                                        "Total": num(i.report["amounts"]["released"]),
                                        "Reason": approval_reason(i)} for i in approved]),
                         hide_index=True, column_config={"Total": st.column_config.NumberColumn(format="$%.2f")})
        else:
            st.caption("None approved yet.")

        st.markdown("#### Rejected")
        if rejected:
            st.dataframe(pd.DataFrame([{"File": i.file_name, "Status": STATUS_WORD[i.status],
                                        "Reason": (i.report or {}).get("headline", "")} for i in rejected]),
                         hide_index=True)
        else:
            st.caption("None rejected.")

        st.markdown("#### Review queue")
        if not held:
            st.caption("Nothing is waiting for a person.")
        for item in held:
            rep = item.report
            with st.expander(f"{item.file_name}: {rep['headline'][:110]}", expanded=len(held) == 1):
                verdict(item.decision, rep["headline"])
                for f in rep["findings"]:
                    if f["severity"] in ("hold", "reject"):
                        st.markdown(f"- **{f['code']}**. {md(f['message'])}")
                if rep["next_steps"]:
                    st.caption("Next: " + " ".join(md(s) for s in rep["next_steps"]))
                review_forms(item, eng, role)
        st.caption(f"Acting as {actor}, {'AP manager' if role == 'ap_manager' else 'AP clerk'}.")


# ---- 4 Audit history -----------------------------------------------------------

def event_text(e: dict) -> str:
    p, ev = e["payload"], e["event"]
    if ev == "batch_started":
        return f"{len(p.get('files', []))} file(s) received"
    if ev == "ingested":
        return f"{p.get('file')}, {p.get('pages')} page(s) read"
    if ev == "extracted":
        issues = p.get("issues") or []
        return (f"Invoice {p.get('invoice_number') or 'number not read'}. Checks at read: "
                f"{', '.join(issues) if issues else 'none'}")
    if ev == "batch_processing":
        return f"{len(p.get('order', []))} invoice(s), in invoice-date order"
    if ev == "decided":
        return f"{p.get('decision')}. {p.get('headline', '')}"
    if ev == "posted":
        h = p.get("ledger_header", {})
        return f"{h.get('invoice_number')} to {h.get('po_number')}, {h.get('total')} ({p.get('via', '').replace('_', ' ')})"
    if ev == "reviewer_action":
        action = p.get("action", "")
        if action == "correct_field" or action == "confirm_po":
            return (f"{p.get('field')} changed from {p.get('before')} to {p.get('after')}. "
                    f"Reason: {p.get('reason')}")
        if action == "approve_exception":
            return (f"Exception approved as {p.get('role', '').replace('_', ' ')}. Overridden: "
                    f"{', '.join(p.get('overridden_codes') or []) or 'none'}. Reason: {p.get('reason')}")
        return f"Rejected by reviewer. Reason: {p.get('reason')}"
    if ev == "rechecked":
        return f"Controls re-run: {p.get('decision')}. {p.get('headline', '')}"
    if ev == "review_refused":
        return p.get("why", "")
    if ev == "reset":
        return "Ledger restored, queue cleared" + (f", earlier log kept as {p['archived_audit']}"
                                                   if p.get("archived_audit") else "")
    return ""


with tab_audit:
    eng = make_engine()
    intact, bad_seq, message = eng.verify_audit()
    if intact:
        st.success(f"Audit chain intact. {message}.")
    else:
        st.error(f"Audit chain broken at entry {bad_seq}: {message}. Do not rely on this log until it is investigated.")

    events = eng.audit.read()
    names = {i.id: i.file_name for i in eng.items()}
    fc1, fc2 = st.columns([2, 3])
    item_pick = fc1.selectbox("Invoice", ["All invoices"] + list(names), key="audit_item",
                              format_func=lambda x: x if x == "All invoices" else names[x])
    kinds = sorted({e["event"] for e in events})
    picked = fc2.multiselect("Event", kinds, default=kinds, key="audit_kinds",
                             format_func=lambda k: EVENT_WORD.get(k, k))
    rows = []
    for e in events:
        if item_pick != "All invoices" and e["item_id"] != item_pick:
            continue
        if e["event"] not in picked:
            continue
        rows.append({"Time": e["ts"].replace("T", " "), "Event": EVENT_WORD.get(e["event"], e["event"]),
                     "By": e["actor"], "Invoice": names.get(e["item_id"], "–") if e["item_id"] else "–",
                     "Detail": event_text(e)})
    st.dataframe(pd.DataFrame(rows), hide_index=True, height=420)
    st.caption(f"{len(rows)} of {len(events)} entries shown. Each entry carries the hash of the one before it.")

    if eng.audit.path.exists():
        st.download_button("Download the audit log", data=eng.audit.path.read_bytes(),
                           file_name="audit.jsonl", mime="application/x-ndjson")
