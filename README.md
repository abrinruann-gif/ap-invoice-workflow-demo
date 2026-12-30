# Invoice decisions

An accounts payable workflow for vendor invoices. It reads each PDF, checks it against the vendor master, the purchase orders and the posted ledger, and returns **Approve**, **Hold**, or **Reject** with a stated reason and next step for every exception. Approved invoices post to the ledger. Every step, including refused actions, is written to a tamper-evident audit log.

It decides whether an invoice may be paid. It does not make payments.

## Set up

Python 3.10 or newer.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**Optional:**

- **Scanned invoices** are read by Tesseract OCR. Install the Tesseract program (`brew install tesseract`, `apt install tesseract-ocr`, or the Windows installer). Without it, a scanned invoice is held for keying.
- **AI fill for gaps** needs `ANTHROPIC_API_KEY` in the environment. Without it the option is off. When it is on, it fills only fields the rules cannot read, only with values it can find on the page, and every filled field goes to review.

## Run it

**The app:**

```bash
streamlit run app.py
```

Open the address it prints. The app works on the project's own data. Use the **Reset demo data** button in the sidebar to restore the seed ledger. The earlier audit log is archived, never deleted.

**The command line:**

```bash
python cli.py selftest                          # the 15 authored scenarios, in a scratch copy
python cli.py --actor ana batch samples/INV-0*.pdf
python cli.py queue
python cli.py --actor ana review <item-id> confirm_po --role ap_clerk --reason "..." --value PO-2026-0446
python cli.py audit
python cli.py reset
```

**The tests:**

```bash
python -m pytest -q                             # 95 tests, about 10 seconds
```

## The four sections

1. **Upload.** Read a batch of PDFs. Each file is read as it arrives: pages, vendor, invoice number, and any checks raised at read.
2. **Processing.** Decide the batch in invoice-date order, so an earlier invoice counts against a later one on the same PO. Each stage shows as it runs. Afterwards you can inspect any invoice: each field with its source (text layer, OCR, derived, or reviewer) and its confidence, each page's read source, the lines matched against the PO, the PO balance as a bar drawn to scale, and every stage's findings.
3. **Decisions.** Approved, rejected, and held invoices, with reasons, and the review queue. Each held invoice offers only the actions its reviewer's role allows.
4. **Audit history.** Every event in order, the tamper check, filters by invoice and event type, and an export.

## How a decision is reached

Nine stages run in order. Each returns findings, and each finding has a severity.

| Stage | What it checks | Stops the run when |
|---|---|---|
| Extraction | Every field read, its source and confidence, and each doubt | Never (holds are reported, the run continues) |
| Duplicate check | Same vendor and invoice number, or the same file, already posted | Always (reject) |
| Vendor master | The name matches an active vendor | Never |
| Invoice date | Not dated after processing, not older than 180 days | Never |
| PO reference | The PO exists, is open, belongs to this vendor, and the currency agrees | Cancelled PO or another vendor's PO (reject) |
| Arithmetic | Line quantity × price, lines to subtotal, subtotal plus tax to total | Never |
| Line matching | Each line matched to a PO line, within quantity, price and amount limits | Never |
| PO balance and tolerance | Cumulative billing against the PO authorisation | Never |

**The rule:** any reject gives Reject. Any hold gives Hold. Otherwise Approve.

A reject stops the run. A hold does not, so the reviewer sees every problem at once. A check whose input is missing is reported as *not evaluated*, never passed silently.

## The reviewer policy

Reviewers act under a role. The app records the name you type, not a verified identity; a real deployment needs a login.

| Finding | AP clerk can approve it | AP manager can approve it | Must be corrected or routed |
|---|---|---|---|
| Low or OCR confidence, ambiguous date, AI-filled field, stale or future date, unstated currency | Yes | Yes | |
| Price variance, quantity or amount beyond the PO line, line not on the PO, over-billing, near-duplicate, currency mismatch | | Yes | |
| Arithmetic error (total or line) | | | Yes, always |
| Missing field, unregistered or blocked vendor, missing PO | | | Yes, always |

The four reviewer actions:

- **Approve exception.** Needs a reason. The controls re-run at the moment of posting, because the ledger may have changed since the hold.
- **Correct a field.** The corrected value replaces the extracted one, and the controls run again. A correction never skips a check.
- **Confirm a PO.** Chooses a likely PO from the candidates. The controls run again. The system never picks a PO itself.
- **Reject.** Closes the invoice without payment.

Every action needs a reason, and every refusal is recorded with its reason.

## Settings

All thresholds are in `config/rules.json`.

| Setting | Value | Meaning |
|---|---|---|
| `tolerance` | 1% of the PO, capped at $250 | The lesser of the two is the allowed over-billing |
| `price_tolerance_pct` | 1% | Unit price variance allowed against the PO |
| `line_match_min_similarity` | 0.6 | How closely an invoice line must match a PO line |
| `arithmetic_tolerance_usd` | 0.01 | Rounding allowed in arithmetic checks |
| `dates.as_of` | 2026-12-25 | The processing date. Set to `null` to use the system clock |
| `dates.stale_after_days` | 180 | Older invoices are held |
| `near_duplicate_window_days` | 30 | Same vendor, same total, within this many days: held as a possible re-bill |
| `currency_corroboration` | true | An unstated or OCR-misread currency is accepted only if the PO and vendor master agree |
| `extraction.min_field_confidence` | 0.85 | Fields read below this are held for checking |
| `extraction.ocr_auto_approve_min_confidence` | 0.90 | OCR-read fields below this are held for checking |
| `extraction.date_order` | MDY | How an ambiguous day/month date is read. Ambiguous dates are always flagged |
| `review_policy` | see above | Which holds each role may approve |

## The test set

Fifteen authored invoices in `samples/scenarios.json`, rendered to PDF by `samples/build_samples.py`. The expected outcomes are data. The engine never reads them, and the tests check each PDF actually shows the condition its scenario claims.

| ID | Scenario | Decision |
|---|---|---|
| INV-001 | Valid invoice, all fields match | Approve |
| INV-002 | Duplicate of a posted invoice | Reject |
| INV-003 | Partial invoice against a larger PO | Approve, 3,000 left on the PO |
| INV-004 | Exceeds the remaining PO balance | Hold |
| INV-005 | Arithmetic error: stated total wrong | Hold |
| INV-006 | Vendor not registered | Hold |
| INV-007 | Scanned, no text layer | Approve, read by OCR |
| INV-008 | Missing PO reference | Hold, with a likely PO |
| INV-009 | Tax included in the total | Approve, at the net amount |
| INV-010 | Line quantity above what the PO allows | Hold |
| CHAIN-A/B/C | Split billing: 4,000, 3,000, 4,000 against a 10,000 PO | Approve, approve, hold |
| X-01 | Extra: blocked vendor | Hold |
| X-02 | Extra: unregistered vendor quoting another vendor's PO | Reject |

INV-006 is held because it names no PO. X-02 is rejected because it quotes another vendor's PO, which is a fraud signal.

## The audit trail

Each entry carries the hash of the entry before it. Editing, deleting, or reordering an entry breaks the chain, and the app and `cli.py audit` report exactly where.

This proves the log was not changed after it was written, with one limit: someone with write access could rewrite the whole chain. To make it tamper-proof, the latest hash has to be recorded somewhere else, such as a separate system or a printed record. That is outside this prototype.

## A demo order

1. **Upload.** Click *Load the five-invoice demo*.
2. **Processing.** Run decisions. Watch the scanned invoice read, and the stages run in date order.
3. **Processing.** Open INV-007: its pages were read by OCR, and its currency was accepted because the PO and vendor master agree. Open INV-009: its net amount is derived from the stated rate.
4. **Decisions.** As a clerk, confirm INV-008's PO. Show that the approval button is disabled for a missing PO.
5. **Audit history.** Show the chain intact, and the confirmation and refusal entries.
6. **Terminal.** Run `python cli.py selftest`: 15 of 15 scenarios match.

## Limits

- **Extraction is rule-based.** It is tuned to the layouts in the test set, and a new layout may read worse. The production path is a document-extraction service feeding the same rules, with its confidence scores.
- **OCR quality drives the scanned case.** On the sample scan, OCR reads about 95% of words correctly, and the figures pass the 90% gate. A worse scan goes to a clerk. The test suite checks this.
- **Identity is self-declared.** The app records the name typed, not a verified user.
- **No segregation of duties.** Nothing stops the same person correcting and approving an invoice.
- **Near-duplicate detection is coarse.** Milestone billing repeats amounts, so a legitimate repeat is held for a look. The fix is to compare invoice descriptions, which the ledger does not yet store.
- **Single user.** There is no locking. Two people deciding the same batch at once would conflict.
- **The line-level match needs a PO line.** An invoice with no line detail is matched on its total only.
- **FX is flagged, not converted.** Non-USD invoices are held for a currency check.
- **Date formats.** Dates like 03-04-2026 are held as ambiguous unless the configured order resolves them.

## Project layout

```
app.py                 the four-section workspace (Streamlit)
cli.py                 the command-line runner, on the same engine
ap/
  ocr.py               page text: text layer where it exists, Tesseract otherwise
  extract.py           field extraction with source, confidence, and issues
  llm.py               optional AI fill, with the grounding guard
  schemas.py           Pydantic schemas every extracted invoice must pass
  reference.py         vendors, POs, PO lines and the posted ledger
  controls.py          the nine stages and the decision rule
  engine.py            batches, date order, posting, review actions, reset
  audit.py             the hash-chained audit log
config/rules.json      every threshold and the reviewer policy
data/                  vendor master, purchase orders, PO lines, seed ledger
samples/               scenarios.json (authored), build_samples.py, the PDFs
tests/                 extraction, controls, engine, samples, CLI and app tests
```

## What I would build next

1. Compare invoice descriptions in the near-duplicate check, and store them in the ledger.
2. Replace the rule-based extraction with a document-extraction service, keeping the rules as they are.
3. Add login, so reviewer identity is verified and segregation of duties can be enforced.
4. Anchor the audit chain's latest hash in a second system.
5. Add goods-receipt matching for a full three-way match.
6. Convert non-USD invoices at a recorded rate.
