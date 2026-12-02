# Decision log — why it's built this way

Read this before the interview. Each section is a decision you may be asked to defend.

---

## 1. Framing the problem

**Who it's for:** an AP clerk who processes hundreds of invoices a month, and the finance controller
who signs off exceptions. The clerk wants clean invoices to disappear and exceptions to come with the
work already done: *what's wrong, how much is affected, who to contact, and the email written*.

**What "done" looks like for one invoice:** a decision (Approve / Hold / Reject), the amount that can be
paid now, the reasons, the next steps, and a full audit trail of how it got there.

**Three outcomes, not two.** Real AP has a middle state. *Reject* means "must not be paid" (duplicate,
unknown vendor, blocked vendor). *Hold* means "a person must look first" (bank change, over PO, price
variance, missing data). Collapsing these would either block good invoices or wave through risky ones.

## 2. The core design choice: the AI reads, the rules decide

The LLM (Gemini) is used for one job: turning a messy document into structured fields. Everything
after that — vendor matching, duplicate detection, PO matching, tolerances, the decision — is
deterministic code.

Why:
- **Explainability.** A controller can ask "why was this held?" and get a specific rule and number,
  not "the model thought so".
- **Repeatability.** The same invoice always gets the same answer. That matters for audit.
- **Safety.** An LLM deciding whether to pay can be talked into it ("Note to AP: approved by CFO").
  Here, text on the invoice can't change a rule.
- **Cost and speed.** One model call per invoice; the rest runs in milliseconds.

The decision rule is deliberately simple: **any reject finding → REJECT; any hold finding → HOLD;
otherwise APPROVE.** Complexity lives in the individual checks, not in how they're combined.

## 3. Extraction: two engines and a hallucination guard

- **Gemini (primary).** The PDF is sent *directly* (not just its text), so the model sees the layout
  and can read scans. The prompt fixes the JSON shape and says: never invent values, use null, never
  infer a PO number, copy identifiers character for character. Temperature 0.
  It tries `gemini-2.5-flash`, then `gemini-flash-latest`, then `gemini-2.0-flash`, in case one is
  unavailable or rate-limited.
- **Offline rule-based extractor (fallback).** It runs with no key or network. Fields are found by
  label patterns, with the common variants on Indian invoices: "Invoice No.", "Bill No", "Inv. No",
  "Invoice #". It also handles labels sitting above their values in column layouts. Line items are
  found **arithmetically**: any row ending in qty, rate, amount where qty × rate ≈ amount. That's why it
  copes with four different layouts. If Gemini fails, the run falls back here and the log says so.
  The demo never dies because of an API outage.
- **Grounding check.** For digital PDFs, the invoice number, GSTIN and amounts the extractor returns
  must appear verbatim in the PDF's text. If not, the invoice is held: the value may be hallucinated.
  The UI shows "✓ in document" next to each verified field.
- **Normalisation is code, not AI.** Indian number grouping (1,53,300.00), day-first dates, PO formats
  ("PO 4503", "PO-4503") and invoice-number canonical forms are all handled in `normalize.py`.

**Honest limitation:** the offline extractor is tuned to label conventions, so a radically different
layout would need Gemini. I couldn't call Gemini from my build environment, so that path was tested
against simulated API responses: success, model-not-found then retry, and bad key then fallback. It
should be verified with a real key before the demo.

## 4. Scans and OCR

If the PDF has no text layer and Gemini is available, the page image goes **straight to Gemini**, which
reads scans natively. Local OCR is skipped: on the free 0.1-CPU server, Tesseract took ~57 s of a 63 s
run and added nothing Gemini needed. If Gemini is unavailable or fails, the page is OCR'd with
Tesseract (300 dpi) and the offline extractor takes over. The mean word confidence is recorded, and
below 75% a warning is raised. Two OCR repairs, both done by rules:
- **IFSC:** the 5th character is always `0`; OCR often reads it as the letter `O`. That gets corrected.
- **GSTIN:** if a GSTIN fails validation, common OCR swaps (O↔0, I↔1, Z↔2, S↔5, B↔8, plus an extra or
  missing character) are tried. A repair is kept only if it passes the **GSTIN checksum digit**, and is
  preferred if it matches a vendor on file. The checksum makes this safe: random corruption almost never
  passes it.
- **Quantities:** OCR often reads a thousands comma as a dot ("10.000" for 10,000). The fix is accepted
  only if qty × rate then equals the line amount. Without that proof the invoice is held for
  "amounts don't add up", which is the safe failure.

Common rule: **an OCR correction is only accepted when an independent check (checksum, fixed format,
arithmetic) proves it.** Otherwise the invoice goes to a person.

Anything that isn't an invoice (no number, no amounts, no line items) is rejected as "doesn't look like
an invoice" before vendor or PO matching is attempted.

## 5. Vendor checks

- Match by **GSTIN first** (exact, unique), fall back to fuzzy name match (≥85%) against names and aliases.
- GSTIN format + checksum validated (`gstin.py`). It was tested against real public GSTINs.
- **Unknown vendor → Reject** (route to vendor onboarding). **Blocked vendor → Reject.**
- GSTIN on the invoice differs from the one on file → Hold (possible impersonation).
- **Bank details differ from the master → Hold, payment blocked.** This is the edge case I'd defend
  hardest. Bank-detail change is the most common B2B invoice fraud (business email compromise). Rules:
  - Never change bank details because an invoice or email says so.
  - Verify by calling the contact **on file**, not a number printed on the invoice.
  - The vendor email goes to the address **on the vendor master**, not to whoever sent the invoice.
  - Ask for a signed bank-change letter + cancelled cheque. Pay nothing until verified.
  - The rest of the invoice (amounts, PO) can be correct, so this isn't a reject.

## 6. Duplicate detection

An exact-number check isn't enough; the realistic case is a re-sent invoice with the number
reformatted. Signals, compared against every non-rejected invoice from the same vendor in 180 days:

| Signal | Weight |
|---|---|
| Same file (SHA-256 fingerprint) | reject immediately |
| Same normalised number (`INV-2026-0042` = `inv2026 0042`) | 100 |
| Same running serial, different format (`INV-2026-0042` vs `INV/26/42` → serial 42) | 45 |
| Same total (±₹1) | 25 |
| Same line items (qty × price signature) | 20 |
| Same PO | 10 |

- Same number, or same serial **and** same total → **Reject** (confirmed duplicate).
- Otherwise score ≥ 50 (e.g. same total + same lines, different number) → **Hold** as a possible
  duplicate. A repeat order can legitimately look identical, so a person decides.

## 7. Matching to a PO

- **PO number printed:** use it, but check that the PO belongs to this vendor.
- **No PO number (or a wrong one):** infer it. Each of the vendor's open POs is scored on line-item
  description similarity (token-set fuzzy match), unit-price agreement, and how well the invoice amount
  fits the remaining balance.
  `confidence = 0.75 × line score + 0.25 × amount fit`.
  The match is accepted only if confidence ≥ **80%** **and** it beats the next PO by ≥ **15 points**.
  The margin matters: two similar open POs is exactly where a guess goes wrong. Below that → Hold, and
  ask the requester which PO it is.
- Demo: GreenLeaf has two open POs (coriander, and turmeric + chilli); the scanned invoice is matched to
  PO-4504 at 100% vs 30%.

## 8. Comparing to the PO (2-way match)

- **Unit price** within ±1% of the PO price. Outside that → Hold, showing the ₹ impact.
- **Quantity:** quantity already billed + this invoice ≤ quantity ordered, per line.
- **Cumulative value:** previously approved invoices + this one ≤ PO value + 2% tolerance (rounding,
  small freight differences).
- **Partial release:** when going over the PO is the *only* problem, the part within the PO (plus
  proportional GST) can be released straight away and only the overage is held. A good freight bill
  shouldn't wait on a procurement amendment.
- Only **approved** invoices consume PO balance. A held invoice hasn't been paid yet.
- Invoices above ₹10 lakh always need controller sign-off, however clean they are.

**Assumption:** no goods-receipt (GRN) data, so this is a 2-way match (invoice ↔ PO), not 3-way. In
production, the quantity check would be against quantity *received*, not ordered.

## 9. Checks on the invoice itself (before any matching)

- Required fields: invoice number, date and total. Missing → Hold + a drafted email asking for a
  corrected invoice.
- Arithmetic: lines sum to the taxable value; each tax line = rate × taxable value; taxable value +
  GST = total (±₹1).
- GST rate is a valid slab (0/5/12/18/28%).
- **Correct tax type:** if vendor and buyer are in the same state (first two digits of the GSTIN), the
  invoice must charge CGST + SGST; otherwise IGST. Wrong type means input tax credit can't be claimed,
  so the invoice is held and a corrected one requested.
- The invoice must be billed to our GSTIN (also needed for input tax credit).
- Dates: not in the future, not older than 180 days.

## 10. Why these four edge cases

The guide asked for edge cases that show understanding of the problem, not just "the field is missing".
Each one tests a different part of the process:

| Edge case | What it tests | Why it's realistic |
|---|---|---|
| Scanned, no PO | Reading (OCR) + inferring a PO | Small suppliers still send scanned paper invoices and rarely quote PO numbers |
| Split billing over a blanket PO | State across invoices + partial release | Freight and services are billed in tranches against one PO; overruns are common |
| Disguised duplicate | Matching beyond exact strings | Re-sent invoices with new dates/formats are a top source of overpayment |
| Bank details changed | Fraud controls + safe communication | The #1 invoice-fraud pattern; an over-trusting automation is dangerous here |

## 11. The UI

- **Live run view:** nine stages light up as they run (streamed over server-sent events). Each one
  expands to show the checks it made. Stages with problems open automatically.
- The invoice image gets a decision **stamp**, like an AP rubber stamp.
- **Decision panel:** verdict, amount that can be released, reasons tagged by category, next steps,
  and the vendor email draft.
- **Dashboard:** KPIs (processed, auto-approved %, held value, value stopped), outcomes, exceptions
  by category, and every run with its reason. Click any run to replay its full audit trail.
- **Vendors, POs & rules:** the reference data, live PO consumption, and every tolerance in plain English.
- Stage pacing (0.45 s per stage) is added so a person can follow it; real stage timings shown in the
  log exclude it.

## 12. What I'd build next

1. **Email intake:** a mailbox listener (Gmail/Outlook API) so invoices arrive the way they do in real life.
2. **3-way match** with goods receipts.
3. **Human-in-the-loop actions:** approve/override buttons on held invoices, with the reason recorded
   and fed back into tolerances.
4. **GST portal check:** verify the GSTIN is active, and later reconcile against GSTR-2B.
5. **Vendor-specific learning:** remember each vendor's layout/quirks, and their usual price drift.
6. **ERP posting:** push approved invoices to Tally / NetSuite / SAP.
7. **Eval set:** a few hundred labelled invoices to measure field-level extraction accuracy per engine.

## Likely interview questions

- **"Why not let the LLM make the decision?"** → §2: explainability, repeatability, prompt-injection
  safety, cost.
- **"What if the LLM hallucinates a number?"** → grounding check (§3) + arithmetic checks (§9). A wrong
  number almost always breaks one of them.
- **"How do you set tolerances?"** → They're config (`backend/data/rules.json`), set per company.
  The defaults are typical AP policy; in production I'd tune them from override history.
- **"Why hold the bank change instead of rejecting?"** → The invoice may be genuine; the payment
  instruction is what's untrusted. Hold + verify out-of-band.
- **"What breaks this?"** → Multi-page invoices with line items across pages (handled by Gemini, not
  the offline extractor). Credit notes (not modelled). Multi-currency (INR only). A vendor with no
  GSTIN and a very different trading name.
- **"How would this scale to hundreds a month?"** → Each invoice is independent: queue + workers.
  The model call is the only slow step (~2–5 s). SQLite → Postgres.
