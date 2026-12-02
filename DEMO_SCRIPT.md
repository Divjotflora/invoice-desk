# Demo script

## Before recording (and before the interview)
1. Open the app link; wait until it loads (up to a minute if it was asleep).
2. Pill (top right) → **Reset demo data**.
3. Pill → **Test connection** → *Connected*.
4. Have `DECISIONS.md` open in another tab for the Q&A.
5. Browser at 100–110% zoom, full screen, notifications off.

---

## 5-minute video (aim for 4:30)

**0:00–0:30 — The problem and the shape of the answer** *(on "Process an invoice")*
> "AP teams get hundreds of PDF invoices a month. Someone opens each one, finds the PO, checks the
> numbers, and decides. I built Invoice Desk: an invoice goes in, and it comes out approved, on hold or
> rejected, with the reasons and next steps. One design choice drives everything: the AI only *reads*
> the invoice. Every decision after that is an explicit rule, so it's explainable and repeatable, and
> text on an invoice can't talk the system into paying."

Point at the 9 stages on the right.

**0:30–1:30 — Happy path** *(Run "Clean digital invoice…")*
> "Apex Packaging, quoting PO-4501." *(stages light up)* "It reads the text layer, Gemini extracts the
> fields, and each key value is checked against the PDF text. These ticks mean the number really is on
> the document, so nothing was hallucinated. Then it checks the maths and GST type. Same-state supply,
> so CGST plus SGST is correct. Vendor found by GSTIN, checksum valid, bank account matches our
> records. No duplicates. PO-4501 matches line by line within 1% tolerance. Approved, ₹2,30,100,
> scheduled by the due date."

**1:30–2:30 — Edge case: bank details changed** *(Run "Vendor asks to be paid into a new bank account")*
> "This is the most common invoice fraud. Everything about this Nimbus invoice is correct: amounts, PO,
> GSTIN. But it asks us to pay a new Yes Bank account." *(vendor stage turns amber)* "So it's on hold
> with payment blocked. Not rejected: the invoice may be real, but the payment instruction isn't
> trusted. Look at the next steps: call the contact on *our* file, not a number on the invoice. And the
> drafted email goes to the address on our vendor master, not whoever sent this."

**2:30–3:20 — Edge case: split billing over a blanket PO** *(Run "Second freight bill…")*
> "Sharma Logistics bills freight in tranches against a ₹5 lakh blanket PO. They already billed 24
> trips in October. This bill is 20 more, which takes the PO to 110%." *(open "Compare against the
> PO")* "40 trips ordered, 44 billed. Instead of holding the whole bill, it releases the ₹2.36 lakh
> that's within the PO and holds only the overage until procurement amends the PO."

**3:20–4:05 — Edge case: disguised duplicate** *(Run "Already-paid invoice re-sent…")*
> "BrightLine already got paid for INV-2026-0042. They've sent it again as INV/26/42 with a new date.
> An exact-match check would miss it." *(open the duplicate stage)* "It compares the running serial,
> amount, line items and PO. The serial matches in a different format and everything else is
> identical, so it's rejected and linked to the original."

**4:05–4:30 — Scanned invoice + dashboard** *(Run the scanned GreenLeaf invoice, then Dashboard)*
> "A scanned paper invoice with no PO number. There's no text layer, so it's OCR'd first."
> *(If the extract stage shows an IFSC or GSTIN repair, mention it: corrections are only accepted
> when they pass the format/checksum rules.)* "Then it *infers* the PO from the line items: 100% for the turmeric and chilli PO against 30% for the
> other open one. It needs both a high score and a clear margin." *(Dashboard)* "Every run is here
> with its outcome and reason, and you can open any of them to replay the full trail."

---

## Live interview — run order
1. Happy path (Apex) → Approve
2. Bank change (Nimbus) → Hold
3. Split billing (Sharma) → Hold with partial release
4. Disguised duplicate (BrightLine) → Reject
5. Scanned, no PO (GreenLeaf) → Approve via inferred PO
6. If time allows: missing number/date (shows the corrected-invoice email)
7. Bonus they may ask for: run the happy path **again** → rejected as an exact duplicate (same file fingerprint)

**If something goes wrong live:** if Gemini errors, the run continues on the offline extractor and the
log says so; point that out as a design feature. If the app was asleep, it wakes in about a minute.
Have the video ready as a backup.

**Things they may try:** uploading their own invoice. Expect **Reject: vendor isn't onboarded**. Their
vendor isn't in Kestrel's vendor master, and that's the correct answer (you can't pay a vendor you
haven't onboarded). Point out that the extraction panel still shows everything it read. With the offline
extractor, an unfamiliar layout may also come out with missing fields. The safe failure mode either way
is Hold or Reject: it never approves an invoice it couldn't fully read and match.
