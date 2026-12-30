"""Command-line runner. The same engine as the app: the same rules, posting and audit trail.

  python cli.py batch samples/INV-0*.pdf       read and decide, showing every stage as it runs
  python cli.py ingest <pdf> [<pdf> ...]       read files only; prints the batch id
  python cli.py decide <batch-id>              decide a batch that has been read
  python cli.py queue [<batch-id>]             the status of each invoice
  python cli.py review <item-id> <action> --role ap_manager --reason "..."   (actions: approve_exception,
                                                correct_field, confirm_po, reject)
  python cli.py audit [--item <item-id>]       every audit entry, and whether the chain is intact
  python cli.py reset                          restore the seed ledger; the audit log is archived
  python cli.py selftest                       run the authored scenarios in a scratch copy and compare

Set AP_ROOT to run against another copy of the project. The self-check never touches the project.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from ap.config import ROOT
from ap.engine import Engine, ReviewError

ICON = {"passed": "✓", "flagged": "!", "stopped": "✕", "skipped": "–"}
DECISION_WORD = {"APPROVE": "APPROVED", "HOLD": "HELD", "REJECT": "REJECTED"}


def project_root() -> Path:
    return Path(os.environ.get("AP_ROOT", ROOT))


def money(value) -> str:
    return "-" if value in (None, "") else f"${float(value):,.2f}"


def print_items(eng: Engine, batch_id: str | None) -> None:
    items = eng.items(batch_id)
    if not items:
        print("No invoices.")
        return
    print(f"{'Item':<30} {'File':<40} {'Status':<22} {'Total':>12}  Reason")
    for it in items:
        total = (it.extraction["invoice"] or {}).get("total")
        reason = it.report["headline"][:70] if it.report else ""
        print(f"{it.id:<30} {it.file_name[:40]:<40} {it.status:<22} {money(total):>12}  {reason}")


def stream_decisions(eng: Engine, batch_id: str, actor: str) -> None:
    """Prints each stage as it runs, then the decision for each invoice."""
    for event in eng.process(batch_id, actor=actor):
        if event["event"] == "start":
            print(f"\n{event['file']}")
        elif event["event"] == "stage":
            print(f"  {ICON.get(event['status'], '·')} {event['stage']}: {event['summary']}")
            for f in event["findings"]:
                if f["severity"] != "info":
                    print(f"      {f['severity']}: {f['message']}")
        elif event["event"] == "decided":
            print(f"  => {DECISION_WORD[event['decision']]}: {event['headline']}")


def cmd_ingest(args) -> int:
    eng = Engine(root=project_root())
    batch_id = eng.ingest(args.files, actor=args.actor)
    print(f"Batch {batch_id}: {len(args.files)} file(s) read. Decide it with: python cli.py decide {batch_id}")
    print_items(eng, batch_id)
    return 0


def cmd_decide(args) -> int:
    eng = Engine(root=project_root())
    stream_decisions(eng, args.batch, args.actor)
    print()
    print(json.dumps(eng.summary(args.batch), indent=2))
    return 0


def cmd_batch(args) -> int:
    eng = Engine(root=project_root())
    batch_id = eng.ingest(args.files, actor=args.actor)
    print(f"Batch {batch_id}: {len(args.files)} file(s) read.")
    stream_decisions(eng, batch_id, args.actor)
    print()
    print_items(eng, batch_id)
    summary = eng.summary(batch_id)
    print(f"\nApproved {summary['posted']}, held {summary['hold']}, rejected {summary['rejected']}. "
          f"Released {money(summary['released'])}, held {money(summary['held'])}.")
    intact, _, message = eng.verify_audit()
    print(f"Audit trail: {message}.")
    return 0 if intact else 1


def cmd_queue(args) -> int:
    print_items(Engine(root=project_root()), args.batch)
    return 0


def cmd_review(args) -> int:
    eng = Engine(root=project_root())
    try:
        result = eng.review(args.item, args.action, actor=args.actor, role=args.role, reason=args.reason,
                            field=args.field, value=args.value)
    except ReviewError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    print(f"{result['item_id']}: {result['status']}. {result['headline']}")
    return 0


def cmd_audit(args) -> int:
    eng = Engine(root=project_root())
    intact, bad, message = eng.verify_audit()
    print(f"Chain {'intact' if intact else 'BROKEN at entry ' + str(bad)}: {message}")
    for e in eng.audit.read():
        if args.item and e["item_id"] != args.item:
            continue
        print(f"{e['seq']:>4} {e['ts']} {e['event']:<16} {e['actor']:<12} {e['item_id'] or '-':<30} "
              f"{json.dumps(e['payload'], sort_keys=True)[:120]}")
    return 0 if intact else 1


def cmd_reset(args) -> int:
    archived = Engine(root=project_root()).reset(actor=args.actor)
    print("Ledger restored to the seed. Queue cleared."
          + (f" The earlier audit log is kept as {archived.name}." if archived else ""))
    return 0


def cmd_selftest(args) -> int:
    """Runs the authored scenarios in a scratch copy, and compares every decision with the expectation."""
    scenarios = json.loads((ROOT / "samples" / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "project"
        shutil.copytree(ROOT / "data", root / "data")
        shutil.copytree(ROOT / "config", root / "config")
        eng = Engine(root=root)
        files = sorted((ROOT / "samples").glob("*.pdf"))[::-1]
        batch_id = eng.ingest(files, actor="selftest")
        for _ in eng.process(batch_id, actor="selftest"):
            pass
        by_file = {it.file_name: it for it in eng.items(batch_id)}
        failures = 0
        print(f"{'Scenario':<10} {'Expected':<9} {'Got':<9} Result")
        for s in scenarios:
            it = by_file[s["file"]]
            holds = sorted({f["code"] for f in it.report["findings"] if f["severity"] in ("hold", "reject")})
            infos = {f["code"] for f in it.report["findings"] if f["severity"] == "info"}
            ok = (it.decision == s["expect"] and holds == sorted(s["hold_codes"])
                  and set(s["info_codes"]) <= infos)
            failures += 0 if ok else 1
            print(f"{s['id']:<10} {s['expect']:<9} {it.decision:<9} {'PASS' if ok else 'FAIL'}")
        intact = eng.verify_audit()[0]
    print(f"\n{len(scenarios) - failures} of {len(scenarios)} scenarios match. "
          f"Audit trail {'intact' if intact else 'broken'}.")
    return 0 if failures == 0 and intact else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli.py", description="Invoice decisions, command line.")
    parser.add_argument("--actor", default=os.environ.get("USER", "cli"), help="Who is acting (recorded).")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ingest", help="Read invoice PDFs into a batch.")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("decide", help="Decide a batch that has been read.")
    p.add_argument("batch")
    p.set_defaults(func=cmd_decide)

    p = sub.add_parser("batch", help="Read and decide invoice PDFs, showing every stage.")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("queue", help="Show the status of each invoice.")
    p.add_argument("batch", nargs="?")
    p.set_defaults(func=cmd_queue)

    p = sub.add_parser("review", help="Take a reviewer action on a held invoice.")
    p.add_argument("item")
    p.add_argument("action", choices=["approve_exception", "correct_field", "confirm_po", "reject"])
    p.add_argument("--role", choices=["ap_clerk", "ap_manager"], required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--field", help="For correct_field: the field to change.")
    p.add_argument("--value", help="The corrected value, or the confirmed PO.")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("audit", help="Show the audit trail and check that it is intact.")
    p.add_argument("--item", help="Only entries for this item.")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("reset", help="Restore the seed ledger and clear the queue.")
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("selftest", help="Check the authored scenarios in a scratch copy.")
    p.set_defaults(func=cmd_selftest)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
