"""The invoice-to-decision pipeline.

Nine stages run in order. Each stage emits events (shown live in the UI) and
adds *findings*. A finding has a severity:

    reject  -> the invoice must not be paid (duplicate, blocked/unknown vendor)
    hold    -> a person must look at it before payment (bank change, over PO ...)
    warn    -> worth noting, does not stop payment
    info    -> context

The decision is a pure function of the findings: any reject -> REJECT, else any
hold -> HOLD, else APPROVE. The model is only used to read the document.
"""
import hashlib
import os
import re
import time
import traceback
from datetime import date, datetime, timedelta, timezone

from rapidfuzz import fuzz

from . import db, extract_llm, extract_rules, reader
from .comms import vendor_email
from .master import COMPANY, PO_BY_NUMBER, POS, RULES, VENDORS, VENDOR_BY_ID, po_value
from .normalize import (core_invoice_number, days_between, digits, inr, mask_account, money,
                        norm_invoice_number, norm_po, parse_date, repair_gstin, repair_ifsc)

STAGES = [
    ("intake", "Receive document"),
    ("read", "Read the document"),
    ("extract", "Extract invoice fields"),
    ("verify", "Check the invoice itself"),
    ("vendor", "Verify the vendor"),
    ("duplicate", "Check for duplicates"),
    ("po_match", "Match to a purchase order"),
    ("amounts", "Compare against the PO"),
    ("decision", "Decide and explain"),
]

CATEGORY_LABELS = {
    "duplicate": "Duplicate",
    "bank_change": "Bank details changed",
    "over_po": "Exceeds PO",
    "price_variance": "Price variance",
    "missing_info": "Missing information",
    "vendor": "Vendor not approved",
    "vendor_identity": "Vendor identity",
    "po_match": "PO match",
    "tax": "Tax / arithmetic",
    "dates": "Dates",
    "approval_limit": "Approval limit",
    "extraction": "Extraction quality",
}


def plural(q, unit):
    if not unit or q == 1 or unit.endswith("s") or unit in ("kg", "g", "l", "ml", "lot"):
        return f"{q:g} {unit or ''}".strip()
    return f"{q:g} {unit + ('es' if unit.endswith(('x', 'ch', 'sh')) else 's')}"


DECISION_WORD = {"APPROVE": "approved", "HOLD": "on hold", "REJECT": "rejected"}


def ending(acct):
    d = digits(acct)
    return f"a/c ending {d[-4:]}" if d else "unknown account"


def short_reason(f, ex, n_blocking):
    d, c = f["data"], f["code"]
    more = f" (+{n_blocking - 1} more)" if n_blocking > 1 else ""
    table = {
        "duplicate_invoice": lambda: f"Duplicate of {d.get('prior_invoice')}, which was already processed",
        "duplicate_file": lambda: "This exact file was already processed",
        "possible_duplicate": lambda: f"Possible duplicate of {d.get('prior_invoice')}",
        "bank_changed": lambda: "Bank account differs from our records; verify before paying",
        "over_po_cumulative": lambda: f"{inr(d.get('over_amount'))} over the PO; {inr(d.get('approvable'))} can be released now",
        "over_po": lambda: f"Invoice is {inr(d.get('over_amount'))} over the PO value",
        "po_exhausted": lambda: "The PO is already fully billed",
        "price_variance": lambda: f"Billed above the PO price ({inr(d.get('impact'))} extra)",
        "missing_invoice_number": lambda: "Invoice number is missing" + (" and so is the date" if any(
            x == "missing_invoice_date" for x in ex.get("_codes", [])) else ""),
        "missing_invoice_date": lambda: "Invoice date is missing",
        "missing_total": lambda: "No total amount found",
        "unknown_vendor": lambda: "Vendor isn't onboarded",
        "not_an_invoice": lambda: "This doesn't look like an invoice",
        "vendor_blocked": lambda: "Vendor is blocked",
        "gstin_mismatch": lambda: "GSTIN doesn't match the vendor on file",
        "po_low_confidence": lambda: "Couldn't tell which PO this is for",
        "po_not_found": lambda: "No open PO for this vendor",
        "po_vendor_mismatch": lambda: "PO belongs to a different vendor",
        "wrong_tax_type": lambda: "Wrong GST type for this supply",
        "arithmetic_mismatch": lambda: "Amounts on the invoice don't add up",
        "tax_math_mismatch": lambda: "GST amount is miscalculated",
        "buyer_gstin_mismatch": lambda: "Billed to a different GSTIN",
        "approval_limit": lambda: "Above the auto-approval limit",
        "ungrounded": lambda: "Extracted values couldn't be traced to the document",
    }
    fn = table.get(c)
    if fn and c.startswith("missing_invoice_number"):
        return fn()
    return (fn() if fn else f["text"][:80]) + more


def nice_date(iso):
    try:
        return date.fromisoformat(iso).strftime("%-d %b %Y")
    except (TypeError, ValueError):
        return iso


# The business runs on Indian time; servers usually run on UTC. Fixed offset, so no tz database needed.
IST = timezone(timedelta(hours=5, minutes=30))


def local_now():
    return datetime.now(IST).replace(tzinfo=None)


def now_iso():
    return local_now().isoformat(timespec="seconds")


class Run:
    def __init__(self, run_id, delay=0.0, today=None, ts=None):
        self.id = run_id
        self.delay = delay
        self.today = today or local_now().date()
        self.ts = ts  # fixed timestamp for seeded history
        self.findings = []
        self.stage_findings = {}
        self.ctx = {}

    def _ts(self):
        return self.ts or local_now().isoformat(timespec="milliseconds")

    def emit(self, stage, status, title, **payload):
        db.execute("INSERT INTO events(run_id, ts, stage, status, title, payload) VALUES (?,?,?,?,?,?)",
                   (self.id, self._ts(), stage, status, title, db.dumps(payload)))

    def add(self, stage, severity, category, code, text, **data):
        f = {"stage": stage, "severity": severity, "category": category, "code": code, "text": text, "data": data}
        self.findings.append(f)
        self.stage_findings.setdefault(stage, []).append(f)
        return f

    def stage(self, key):
        return _Stage(self, key)


class _Stage:
    def __init__(self, run, key):
        self.run, self.key = run, key
        self.title = dict(STAGES)[key]
        self.checks = []
        self.data = {}
        self.summary = ""
        self.highlight = False

    def check(self, label, status, detail=""):
        self.checks.append({"label": label, "status": status, "detail": detail})

    def __enter__(self):
        self.run.emit(self.key, "running", self.title)
        if self.run.delay:  # pacing so a person can follow the live view; excluded from stage timings
            time.sleep(self.run.delay)
        self.t0 = time.time()
        return self

    def __exit__(self, exc_type, exc, tb):
        ms = int((time.time() - self.t0) * 1000)
        if exc_type:
            self.run.emit(self.key, "fail", self.title, summary=f"Stage crashed: {exc}", checks=self.checks,
                          data=self.data, ms=ms)
            return False
        sev = [f["severity"] for f in self.run.stage_findings.get(self.key, [])]
        statuses = [c["status"] for c in self.checks]
        if "reject" in sev or (not sev and "fail" in statuses):
            status = "fail"
        elif "hold" in sev:
            status = "warn"
        elif "warn" in sev or "warn" in statuses or (not sev and "fail" in statuses):
            status = "warn"
        else:
            status = "pass"
        self.run.emit(self.key, status, self.title, summary=self.summary, checks=self.checks, data=self.data,
                      findings=self.run.stage_findings.get(self.key, []), ms=ms, highlight=self.highlight)


# ----------------------------------------------------------------------------- helpers

def _ledger_consumption(po_number, exclude_run):
    rows = db.query("""SELECT pc.line_idx, SUM(pc.quantity) q, SUM(pc.amount) a FROM po_consumption pc
                       JOIN runs r ON r.id = pc.run_id
                       WHERE pc.po_number=? AND r.decision='APPROVE' AND pc.run_id != ?
                       GROUP BY pc.line_idx""", (po_number, exclude_run))
    return {r["line_idx"]: {"qty": r["q"] or 0, "amount": r["a"] or 0} for r in rows}


def _po_status(po, exclude_run):
    cons = _ledger_consumption(po["po_number"], exclude_run)
    lines = []
    for i, l in enumerate(po["lines"]):
        billed = cons.get(i, {"qty": 0, "amount": 0})
        ordered_amt = l["quantity"] * l["unit_price"]
        lines.append({"idx": i, "description": l["description"], "ordered_qty": l["quantity"], "unit": l["unit"],
                      "unit_price": l["unit_price"], "billed_qty": billed["qty"], "billed_amount": billed["amount"],
                      "remaining_qty": round(l["quantity"] - billed["qty"], 3),
                      "remaining_amount": round(ordered_amt - billed["amount"], 2)})
    value = po_value(po)
    billed = round(sum(x["billed_amount"] for x in lines), 2)
    return {"po_number": po["po_number"], "value": value, "billed": billed, "remaining": round(value - billed, 2),
            "lines": lines}


def _line_sig(items):
    return "|".join(sorted(f"{round(i['quantity'] or 0, 2)}x{round(i['unit_price'] or 0, 2)}" for i in items))


def _grounded(value, text_norm):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        cands = {f"{value:.2f}", f"{value:,.2f}"}
        s = text_norm.replace(",", "")
        return any(c.replace(",", "") in s for c in cands)
    v = "".join(ch for ch in str(value).upper() if ch.isalnum())
    return v in text_norm.replace(" ", "") if len(v) >= 3 else None


# ----------------------------------------------------------------------------- the pipeline

def process(run_id, pdf_bytes, filename, source="upload", engine="auto", delay=None, today=None, ts=None):
    delay = float(os.environ.get("STAGE_DELAY", "0.45")) if delay is None else delay
    run = Run(run_id, delay=delay, today=today, ts=ts)
    t_start = time.time()
    created = ts or now_iso()
    db.execute("INSERT INTO runs(id, created_at, filename, source, status) VALUES (?,?,?,?,?)",
               (run_id, created, filename, source, "running"))
    try:
        result = _run(run, pdf_bytes, filename, engine)
        duration = int((time.time() - t_start) * 1000)
        _persist(run, result, duration, ts)
    except Exception as e:  # never leave a run hanging in the UI
        traceback.print_exc()
        run.emit("decision", "fail", "Pipeline error", summary=f"{e.__class__.__name__}: {e}")
        db.execute("UPDATE runs SET status='error', finished_at=?, headline=? WHERE id=?",
                   (now_iso(), f"Pipeline error: {e}", run_id))
    return run_id


def _run(run, pdf_bytes, filename, engine_pref):
    rules = RULES
    ctx = run.ctx

    # 1 ---------------------------------------------------------------- intake
    with run.stage("intake") as st:
        file_hash = hashlib.sha256(pdf_bytes).hexdigest()
        pages = reader.page_count(pdf_bytes)
        ctx["file_hash"] = file_hash
        st.data = {"filename": filename, "size_kb": round(len(pdf_bytes) / 1024, 1), "pages": pages,
                   "sha256": file_hash[:16]}
        st.check("File is a readable PDF", "pass", f"{pages} page(s), {st.data['size_kb']} KB")
        st.check("Fingerprint taken", "pass", f"SHA-256 {file_hash[:12]}… — used to spot re-sent files")
        st.summary = f"{filename} · {pages} page(s)"

    # 2 ---------------------------------------------------------------- read
    with run.stage("read") as st:
        # When Gemini is available it reads scanned pages itself (vision), so local OCR is skipped:
        # on a small server Tesseract costs ~1 minute and adds nothing. It still runs as a fallback.
        llm_planned = engine_pref in ("auto", "gemini") and extract_llm.available()
        doc = reader.read_document(pdf_bytes, run_ocr=not llm_planned)
        ctx["doc"] = doc
        if doc["method"] == "text_layer":
            st.check("Machine-readable text layer", "pass", f"{doc['chars']} characters")
            st.summary = "Digital PDF — read the embedded text"
        elif doc["method"] == "image":
            st.check("Machine-readable text layer", "info", "None — this looks like a scanned image")
            st.check("Page image", "pass", "Sent to Gemini, which reads the scan directly; local OCR is kept as the fallback")
            st.summary = "Scanned image — Gemini will read the page image"
            st.highlight = True
        else:
            st.check("Machine-readable text layer", "info", "None — this looks like a scanned image")
            conf = doc.get("ocr_confidence") or 0
            if doc.get("error"):
                st.check("OCR", "warn", doc["error"])
            else:
                st.check("OCR (Tesseract)", "pass" if conf >= 0.75 else "warn",
                         f"{doc['chars']} characters at {conf:.0%} mean word confidence")
            if conf < 0.75:
                run.add("read", "warn", "extraction", "low_ocr_conf",
                        f"Scan quality is low (OCR confidence {conf:.0%}); extracted values are double-checked.")
            st.summary = f"Scanned image — OCR at {conf:.0%} confidence"
            st.highlight = True
        st.data = {"method": doc["method"], "text": doc["text"][:5000], "ocr_confidence": doc.get("ocr_confidence")}

    # 3 ---------------------------------------------------------------- extract
    with run.stage("extract") as st:
        used = None
        raw = None
        use_llm = engine_pref in ("auto", "gemini") and extract_llm.available()
        if engine_pref == "gemini" and not extract_llm.available():
            st.check("Gemini", "warn", "No API key configured — falling back to the offline extractor")
        if use_llm:
            try:
                r = extract_llm.extract(pdf_bytes, ocr_text=doc["text"] if doc["method"] == "ocr" else None)
                raw, used = r["data"], f"Gemini ({r['model']})"
                st.check("AI extraction", "pass",
                         f"{r['model']} read the document in {r['latency_ms']} ms"
                         + (f" · {r['usage']['input_tokens']}→{r['usage']['output_tokens']} tokens"
                            if r['usage'].get('input_tokens') else ""))
            except Exception as e:
                st.check("AI extraction", "warn", f"Unavailable ({e}); used the offline extractor instead")
                run.add("extract", "warn", "extraction", "llm_fallback",
                        "AI extraction was unavailable, so the offline rule-based extractor was used.")
        if raw is None:
            if doc["method"] == "image":  # OCR was skipped for Gemini; Gemini failed, so OCR now
                o = reader.ocr(pdf_bytes)
                doc.update({"method": "ocr", "text": o["text"], "chars": len(o["text"]), "ocr_confidence": o["confidence"]})
                st.check("OCR fallback (Tesseract)", "pass" if o["confidence"] >= 0.75 else "warn",
                         f"{len(o['text'])} characters at {o['confidence']:.0%} mean word confidence")
            raw = extract_rules.extract(doc["text"], COMPANY["gstin"])
            used = "Offline rule-based extractor"
            st.check("Rule-based extraction", "pass", "Label patterns + arithmetic line-item detection")
        ctx["engine"] = used
        ex = _normalise(raw)
        ctx["ex"] = ex

        # grounding: does each key value actually appear in the document text?
        text_norm = "".join(ch for ch in doc["text"].upper() if ch.isalnum() or ch in ".,")
        fields = []
        for key, label in [("vendor_name", "Vendor"), ("vendor_gstin", "Vendor GSTIN"), ("invoice_number", "Invoice no."),
                           ("invoice_date", "Invoice date"), ("due_date", "Due date"), ("po_reference", "PO reference"),
                           ("buyer_gstin", "Billed-to GSTIN"), ("subtotal", "Taxable value"), ("tax_total", "GST"),
                           ("total", "Total payable")]:
            val = ex.get(key)
            g = None
            if key in ("invoice_number", "vendor_gstin", "subtotal", "total") and doc["method"] == "text_layer":
                g = _grounded(ex.get("raw_" + key, val) if key == "vendor_gstin" else val, text_norm)
            fields.append({"key": key, "label": label, "value": val, "grounded": g})
        ungrounded = [f["label"] for f in fields if f["grounded"] is False]
        if ungrounded:
            run.add("extract", "hold", "extraction", "ungrounded",
                    f"{', '.join(ungrounded)} could not be found in the document text — the extracted value may be wrong.")
            st.check("Values traceable to the document", "warn", ", ".join(ungrounded) + " not found in text")
        elif doc["method"] == "text_layer":
            st.check("Values traceable to the document", "pass", "Invoice no., GSTIN and amounts appear verbatim in the PDF")
        if ex.get("gstin_repair"):
            st.check("GSTIN read from scan", "info",
                     f"OCR read {ex['gstin_repair']['original']}; repaired to {ex['vendor_gstin']} using the checksum digit")
        if ex.get("gstin_repair") or ex.get("ifsc_repaired"):
            st.highlight = True
        if ex.get("ifsc_repaired"):
            st.check("IFSC read from scan", "info", f"Corrected OCR letter 'O' to digit '0': {ex['bank']['ifsc']}")
        st.check("Line items", "pass" if ex["line_items"] else "warn", f"{len(ex['line_items'])} found")
        st.data = {"engine": used, "fields": fields, "line_items": ex["line_items"], "taxes": ex["taxes"],
                   "bank": ex.get("bank"), "notes": ex.get("notes")}
        st.summary = f"{used} · {sum(1 for f in fields if f['value'] not in (None, ''))}/{len(fields)} fields"

    # 4 ---------------------------------------------------------------- verify the invoice itself
    with run.stage("verify") as st:
        missing = []
        if not ex.get("invoice_number"):
            missing.append("invoice number")
            run.add("verify", "hold", "missing_info", "missing_invoice_number",
                    "No invoice number on the document — it can't be recorded or checked for duplicates.")
        if not ex.get("invoice_date"):
            missing.append("invoice date")
            run.add("verify", "hold", "missing_info", "missing_invoice_date",
                    "No invoice date — GST credit timing and payment terms can't be determined.")
        if not ex.get("invoice_number") and ex.get("total") is None and not ex["line_items"]:
            run.add("verify", "reject", "missing_info", "not_an_invoice",
                    "This document doesn't look like an invoice: no invoice number, no amounts and no line items were found.")
        if ex.get("total") is None:
            missing.append("total")
            run.add("verify", "hold", "missing_info", "missing_total", "No total amount payable could be found.")
        st.check("Required fields present", "fail" if missing else "pass",
                 ("Missing: " + ", ".join(missing)) if missing else "Invoice no., date, vendor and total all present")

        tol = rules["arithmetic_tolerance_abs"]
        items = ex["line_items"]
        lines_sum = round(sum(i["amount"] or 0 for i in items), 2)
        sub = ex.get("subtotal")
        if sub is None and items:
            sub = ex["subtotal"] = lines_sum
        if items and sub is not None:
            ok = abs(lines_sum - sub) <= tol
            st.check("Line items add up to taxable value", "pass" if ok else "fail",
                     f"{inr(lines_sum)} vs {inr(sub)}")
            if not ok:
                run.add("verify", "hold", "tax", "arithmetic_mismatch",
                        f"Line items total {inr(lines_sum)} but the invoice states a taxable value of {inr(sub)}.")
        bad_line = [i for i in items if i["quantity"] and i["unit_price"] and abs(i["quantity"] * i["unit_price"] - i["amount"]) > tol]
        if bad_line:
            run.add("verify", "hold", "tax", "arithmetic_mismatch",
                    f"{len(bad_line)} line(s) where quantity × rate ≠ amount.")

        taxes = ex["taxes"]
        tax_total = ex.get("tax_total") or 0
        for t in taxes:
            if sub and t.get("rate") is not None:
                expected = round(sub * t["rate"] / 100, 2)
                if abs(expected - (t["amount"] or 0)) > max(tol, 0.005 * expected):
                    run.add("verify", "hold", "tax", "tax_math_mismatch",
                            f"{t['type']} @ {t['rate']:g}% should be {inr(expected)} on {inr(sub)}, invoice shows {inr(t['amount'])}.")
        rates = {round(sum(t["rate"] for t in taxes if t["type"] in ("CGST", "SGST", "UTGST")) or
                       sum(t["rate"] for t in taxes if t["type"] == "IGST"), 2)} if taxes else set()
        eff_rate = next(iter(rates)) if rates else None
        if eff_rate is not None:
            ok = eff_rate in rules["valid_gst_rates"]
            st.check("GST rate is a valid slab", "pass" if ok else "fail", f"{eff_rate:g}%")
            if not ok:
                run.add("verify", "hold", "tax", "invalid_gst_rate", f"GST rate {eff_rate:g}% is not a valid GST slab.")
        if sub is not None and ex.get("total") is not None:
            calc = round(sub + tax_total, 2)
            ok = abs(calc - ex["total"]) <= tol
            st.check("Taxable value + GST = total", "pass" if ok else "fail", f"{inr(sub)} + {inr(tax_total)} = {inr(calc)} · invoice says {inr(ex['total'])}")
            if not ok:
                run.add("verify", "hold", "tax", "arithmetic_mismatch",
                        f"Taxable value plus GST is {inr(calc)} but the invoice total is {inr(ex['total'])}.")

        # intra- vs inter-state tax: decides whether we can claim input tax credit
        vg = ex.get("vendor_gstin")
        if vg and taxes:
            vendor_state, buyer_state = vg[:2], COMPANY["state_code"]
            types = {t["type"] for t in taxes}
            expected = "CGST + SGST" if vendor_state == buyer_state else "IGST"
            found = "IGST" if "IGST" in types else "CGST + SGST"
            ok = expected == found
            st.check("Correct tax type for the supply", "pass" if ok else "fail",
                     f"{'Same state' if vendor_state == buyer_state else 'Inter-state'} supply → {expected}")
            if not ok:
                run.add("verify", "hold", "tax", "wrong_tax_type",
                        f"Charged {found} but a {'same-state' if expected != 'IGST' else 'inter-state'} supply needs {expected}; input tax credit would be blocked.",
                        expected=expected, found=found, vendor_state=ex.get("vendor_state") or vendor_state)

        bg = ex.get("buyer_gstin")
        if not bg:
            st.check("Billed to our GSTIN", "warn", "No buyer GSTIN printed")
            run.add("verify", "warn", "tax", "buyer_gstin_missing",
                    "Our GSTIN isn't on the invoice; input tax credit may be denied.")
        elif bg != COMPANY["gstin"]:
            st.check("Billed to our GSTIN", "fail", f"Invoice is billed to {bg}")
            run.add("verify", "hold", "tax", "buyer_gstin_mismatch",
                    f"The invoice is billed to GSTIN {bg}, not ours ({COMPANY['gstin']}).")
        else:
            st.check("Billed to our GSTIN", "pass", bg)

        idate = ex.get("invoice_date")
        if idate:
            age = (run.today - date.fromisoformat(idate)).days
            if age < 0:
                run.add("verify", "hold", "dates", "future_date", f"Invoice is dated {idate}, which is in the future.")
                st.check("Invoice date is plausible", "fail", f"{idate} is in the future")
            elif age > rules["max_invoice_age_days"]:
                run.add("verify", "hold", "dates", "stale_invoice", f"Invoice is {age} days old — older than the {rules['max_invoice_age_days']}-day limit.")
                st.check("Invoice date is plausible", "fail", f"{age} days old")
            else:
                st.check("Invoice date is plausible", "pass", f"{idate} ({age} days ago)")
        st.summary = "Fields complete, maths and tax consistent" if not run.stage_findings.get("verify") else \
            f"{len(run.stage_findings['verify'])} issue(s) on the document"

    # 5 ---------------------------------------------------------------- vendor
    vendor = None
    with run.stage("vendor") as st:
        method, score = None, 0
        if ex.get("vendor_gstin"):
            vendor = next((v for v in VENDORS if v["gstin"] == ex["vendor_gstin"]), None)
            if vendor:
                method, score = "GSTIN", 100
        name_best = None
        if ex.get("vendor_name"):
            for v in VENDORS:
                for nm in [v["name"]] + v.get("aliases", []):
                    s = fuzz.WRatio(ex["vendor_name"].lower(), nm.lower())
                    if not name_best or s > name_best[1]:
                        name_best = (v, s)
        if not vendor and name_best and name_best[1] >= rules["vendor_name_match_min"]:
            vendor, method, score = name_best[0], "name", name_best[1]
        ctx["vendor"] = vendor
        if not vendor:
            st.check("Vendor in vendor master", "fail", f"No match for '{ex.get('vendor_name')}' / {ex.get('vendor_gstin')}")
            run.add("vendor", "reject", "vendor", "unknown_vendor",
                    f"'{ex.get('vendor_name') or 'Unknown'}' is not an onboarded vendor. Payment can't be made until they complete vendor onboarding.")
            st.summary = "Vendor not found in master"
        else:
            st.check("Vendor in vendor master", "pass", f"{vendor['name']} ({vendor['id']}) — matched on {method}"
                     + (f", {score:.0f}% name similarity" if method == "name" else ""))
            gv = ex.get("gstin_check") or {}
            if ex.get("vendor_gstin"):
                st.check("GSTIN format and checksum", "pass" if gv.get("valid") else "fail",
                         gv.get("reason", "") + (f" · {gv.get('state')}" if gv.get("state") else ""))
                if ex["vendor_gstin"] != vendor["gstin"]:
                    run.add("vendor", "hold", "vendor_identity", "gstin_mismatch",
                            f"GSTIN on invoice ({ex['vendor_gstin']}) differs from the one on file for {vendor['name']} ({vendor['gstin']}).")
                    st.check("GSTIN matches vendor master", "fail", f"File has {vendor['gstin']}")
            else:
                st.check("GSTIN format and checksum", "warn", "No GSTIN printed")
                run.add("vendor", "warn", "vendor_identity", "no_vendor_gstin", "Vendor GSTIN not printed on invoice.")
            if vendor["status"] != "approved":
                st.check("Vendor is active", "fail", vendor.get("blocked_reason", vendor["status"]))
                run.add("vendor", "reject", "vendor", "vendor_blocked",
                        f"{vendor['name']} is {vendor['status']}: {vendor.get('blocked_reason', '')}")
            else:
                st.check("Vendor is active", "pass", f"Approved · {vendor['category']}")

            b = ex.get("bank")
            mb = vendor["bank"]
            if b and (b.get("account_number") or b.get("ifsc")):
                acct_ok = digits(b.get("account_number")) == digits(mb["account_number"])
                ifsc_ok = (b.get("ifsc") or "") == mb["ifsc"]
                if acct_ok and ifsc_ok:
                    st.check("Bank details match records", "pass",
                             f"{mb['bank_name']} {mask_account(mb['account_number'])}, IFSC {mb['ifsc']}")
                else:
                    detail = (f"Invoice: {b.get('bank_name') or '?'} {mask_account(b.get('account_number'))} / {b.get('ifsc')} · "
                              f"On file: {mb['bank_name']} {mask_account(mb['account_number'])} / {mb['ifsc']}")
                    st.check("Bank details match records", "fail", detail)
                    run.add("vendor", "hold", "bank_change", "bank_changed",
                            f"Invoice asks for payment to a different bank account ({b.get('bank_name') or 'unknown bank'}, "
                            f"{ending(b.get('account_number'))}) than the one on file "
                            f"({mb['bank_name']}, {ending(mb['account_number'])}). "
                            "This is the most common invoice-fraud pattern; payment is blocked until the change is "
                            f"verified by calling {vendor['contact']} on {vendor['phone']} (the number on file).",
                            invoice_bank=b, master_bank={**mb, "account_number": mask_account(mb["account_number"])})
                    if ex.get("notes"):
                        st.check("Invoice note", "warn", ex["notes"])
            else:
                st.check("Bank details match records", "info", "No bank details printed — would pay to the account on file")
            st.summary = f"{vendor['name']} · matched on {method}"
            st.data = {"vendor": {k: vendor[k] for k in ("id", "name", "gstin", "state", "status", "category", "contact", "email", "phone")},
                       "match_method": method, "match_score": score}

    # 6 ---------------------------------------------------------------- duplicates
    with run.stage("duplicate") as st:
        signals_out = []
        same_file = db.query("SELECT id, invoice_number, created_at, decision FROM runs "
                             "WHERE file_hash=? AND id != ? AND status='done' ORDER BY created_at", (ctx["file_hash"], run.id))
        if same_file:
            p = same_file[0]
            run.add("duplicate", "reject", "duplicate", "duplicate_file",
                    f"This exact file was already processed on {nice_date(p['created_at'][:10])} (invoice {p['invoice_number'] or '—'}, decision {p['decision']}).",
                    prior_run=p["id"])
            st.check("Same file seen before", "fail", f"Identical fingerprint — run {p['id'][:8]}")
        else:
            st.check("Same file seen before", "pass", "New file")
        if vendor and not same_file:
            norm = norm_invoice_number(ex.get("invoice_number"))
            core = core_invoice_number(ex.get("invoice_number"))
            sig = _line_sig(ex["line_items"])
            prior = db.query("SELECT l.*, r.created_at, r.decision rdecision FROM ledger l JOIN runs r ON r.id=l.run_id "
                             "WHERE l.vendor_id=? AND l.run_id != ? AND l.decision != 'REJECT'", (vendor["id"], run.id))
            best = None
            for p in prior:
                if ex.get("invoice_date") and p["invoice_date"] and days_between(ex["invoice_date"], p["invoice_date"]) > rules["duplicate_lookback_days"]:
                    continue
                s = {
                    "Same invoice number": bool(norm) and norm == p["norm_number"],
                    "Same serial in a different format": bool(core) and core == p["core_number"] and norm != p["norm_number"],
                    "Same total": ex.get("total") is not None and p["total"] is not None and abs(ex["total"] - p["total"]) <= 1,
                    "Same line items": bool(sig) and sig == p["line_sig"],
                    "Same PO": bool(ex.get("po_number")) and ex.get("po_number") == p["po_number"],
                }
                score = (100 * s["Same invoice number"] + 45 * s["Same serial in a different format"] + 25 * s["Same total"]
                         + 20 * s["Same line items"] + 10 * s["Same PO"])
                if not best or score > best[0]:
                    best = (score, p, s)
            if best and best[0] >= 50:
                score, p, s = best
                hits = [k for k, v in s.items() if v]
                signals_out = [{"signal": k, "hit": v} for k, v in s.items()]
                if s["Same invoice number"] or (s["Same serial in a different format"] and s["Same total"]):
                    run.add("duplicate", "reject", "duplicate", "duplicate_invoice",
                            f"Duplicate of invoice {p['invoice_number']} (dated {nice_date(p['invoice_date'])}, processed {nice_date(p['created_at'][:10])}, "
                            f"{DECISION_WORD.get(p['rdecision'], p['rdecision'])}). Matching signals: {', '.join(h[0].lower() + h[1:] for h in hits)}.",
                            prior_run=p["run_id"], prior_invoice=p["invoice_number"])
                    st.check("Matches an earlier invoice", "fail", f"{p['invoice_number']} → {', '.join(hits)}")
                else:
                    run.add("duplicate", "hold", "duplicate", "possible_duplicate",
                            f"Looks similar to invoice {p['invoice_number']} ({', '.join(hits).lower()}) — confirm it isn't a re-submission.",
                            prior_run=p["run_id"], prior_invoice=p["invoice_number"])
                    st.check("Matches an earlier invoice", "warn", f"{p['invoice_number']} → {', '.join(hits)}")
                st.data = {"compared_with": p["invoice_number"], "prior_run": p["run_id"], "signals": signals_out, "score": score}
            else:
                st.check("Matches an earlier invoice", "pass",
                         f"Compared with {len(prior)} earlier invoice(s) from this vendor on number, serial, amount, lines and PO")
        elif not vendor:
            st.check("Matches an earlier invoice", "info", "Skipped — vendor unknown")
        st.summary = "No duplicates" if not run.stage_findings.get("duplicate") else \
            short_reason(run.stage_findings["duplicate"][0], ex, 1)

    # 7 ---------------------------------------------------------------- PO match
    po = None
    with run.stage("po_match") as st:
        ref = ex.get("po_number")
        candidates = []
        if vendor:
            if ref and ref in PO_BY_NUMBER:
                po = PO_BY_NUMBER[ref]
                if po["vendor_id"] != vendor["id"]:
                    st.check("PO belongs to this vendor", "fail", f"{ref} was raised on {VENDOR_BY_ID[po['vendor_id']]['name']}")
                    run.add("po_match", "hold", "po_match", "po_vendor_mismatch",
                            f"{ref} belongs to {VENDOR_BY_ID[po['vendor_id']]['name']}, not {vendor['name']}.")
                    po = None
                else:
                    st.check("PO reference on invoice", "pass", f"{ex.get('po_reference')} → {ref}")
                    ctx["po_method"], ctx["po_conf"] = "explicit", 1.0
            elif ref:
                st.check("PO reference on invoice", "warn", f"{ex.get('po_reference')} does not exist")
            else:
                st.check("PO reference on invoice", "info", "None printed — inferring from vendor and line items")

            if po is None and not any(f["code"] == "po_vendor_mismatch" for f in run.findings):
                open_pos = [p for p in POS if p["vendor_id"] == vendor["id"]]
                for p in open_pos:
                    status = _po_status(p, run.id)
                    if status["remaining"] <= 0:
                        continue
                    line_scores, mapping = [], []
                    for i, il in enumerate(ex["line_items"]):
                        best = max(((j, fuzz.token_set_ratio(il["description"].lower(), pl["description"].lower()))
                                    for j, pl in enumerate(p["lines"])), key=lambda x: x[1])
                        pl = p["lines"][best[0]]
                        price_f = 1.0 if il["unit_price"] and abs(il["unit_price"] - pl["unit_price"]) / pl["unit_price"] <= 0.05 else 0.6
                        line_scores.append(best[1] / 100 * price_f)
                        mapping.append({"invoice_line": i, "po_line": best[0], "similarity": best[1]})
                    line_score = sum(line_scores) / len(line_scores) if line_scores else 0
                    sub = ex.get("subtotal") or 0
                    amt_fit = min(sub, status["remaining"]) / max(sub, status["remaining"]) if sub and status["remaining"] else 0
                    conf = round(0.75 * line_score + 0.25 * amt_fit, 3)
                    candidates.append({"po_number": p["po_number"], "description": p["description"], "confidence": conf,
                                       "line_score": round(line_score, 3), "amount_fit": round(amt_fit, 3),
                                       "remaining": status["remaining"], "mapping": mapping})
                candidates.sort(key=lambda c: -c["confidence"])
                if candidates:
                    top = candidates[0]
                    margin = top["confidence"] - (candidates[1]["confidence"] if len(candidates) > 1 else 0)
                    if top["confidence"] >= rules["po_inference_min_confidence"] and margin >= 0.15:
                        po = PO_BY_NUMBER[top["po_number"]]
                        ctx["po_method"], ctx["po_conf"] = "inferred", top["confidence"]
                        st.highlight = True
                        st.check("PO inferred from line items", "pass",
                                 f"{top['po_number']} at {top['confidence']:.0%} confidence (next best "
                                 f"{candidates[1]['po_number'] + ' at ' + format(candidates[1]['confidence'], '.0%') if len(candidates) > 1 else 'none'})")
                        if ref:
                            run.add("po_match", "warn", "po_match", "po_ref_wrong",
                                    f"Invoice quotes {ex.get('po_reference')}, which doesn't exist; matched to {top['po_number']} from its line items.")
                        else:
                            run.add("po_match", "info", "po_match", "po_inferred",
                                    f"No PO number on the invoice; matched to {top['po_number']} from vendor and line items ({top['confidence']:.0%} confidence).")
                    else:
                        st.check("PO inferred from line items", "fail",
                                 f"Best candidate {top['po_number']} only {top['confidence']:.0%} confident")
                        run.add("po_match", "hold", "po_match", "po_low_confidence",
                                f"Couldn't confidently match a PO (best guess {top['po_number']} at {top['confidence']:.0%}). A buyer needs to confirm which PO this is for.")
                else:
                    st.check("Open POs for this vendor", "fail", "None with a remaining balance")
                    run.add("po_match", "hold", "po_match", "po_not_found",
                            f"No open purchase order with remaining balance for {vendor['name']}.")
        else:
            st.check("PO match", "info", "Skipped — vendor unknown")
        ctx["po"] = po
        st.data = {"po_number": po["po_number"] if po else None, "method": ctx.get("po_method"),
                   "confidence": ctx.get("po_conf"), "candidates": candidates[:4]}
        st.summary = (f"{po['po_number']} · {ctx['po_method']}" + (f" ({ctx['po_conf']:.0%})" if ctx.get("po_method") == "inferred" else "")) if po else "No PO matched"

    # 8 ---------------------------------------------------------------- amounts vs PO
    approvable = None
    with run.stage("amounts") as st:
        consumption = []
        if po:
            status = _po_status(po, run.id)
            rows = []
            line_over = False
            for i, il in enumerate(ex["line_items"]):
                best = max(((j, fuzz.token_set_ratio(il["description"].lower(), pl["description"].lower()))
                            for j, pl in enumerate(po["lines"])), key=lambda x: x[1])
                j, sim = best
                pl = status["lines"][j]
                row = {"invoice": il, "po_line": pl, "similarity": sim}
                if sim < 60:
                    run.add("amounts", "hold", "price_variance", "line_not_on_po",
                            f"'{il['description']}' isn't on {po['po_number']}.")
                    row["status"] = "fail"
                    rows.append(row)
                    continue
                var_pct = (il["unit_price"] - pl["unit_price"]) / pl["unit_price"] * 100 if pl["unit_price"] else 0
                row["price_variance_pct"] = round(var_pct, 2)
                row["status"] = "pass"
                if abs(var_pct) > rules["unit_price_tolerance_pct"]:
                    impact = (il["unit_price"] - pl["unit_price"]) * (il["quantity"] or 0)
                    run.add("amounts", "hold", "price_variance", "price_variance",
                            f"'{pl['description']}' billed at {inr(il['unit_price'])} vs PO price {inr(pl['unit_price'])} "
                            f"({var_pct:+.1f}%, tolerance ±{rules['unit_price_tolerance_pct']:g}%) — {inr(impact)} extra.",
                            impact=impact)
                    row["status"] = "fail"
                qty_after = pl["billed_qty"] + (il["quantity"] or 0)
                row["qty_after"] = qty_after
                if qty_after > pl["ordered_qty"] + 1e-6:
                    line_over = True
                    row["over_qty"] = round(qty_after - pl["ordered_qty"], 3)
                    row["status"] = "fail"
                consumption.append({"line_idx": j, "quantity": il["quantity"] or 0, "amount": il["amount"] or 0})
                rows.append(row)

            sub = ex.get("subtotal") or 0
            after = status["billed"] + sub
            limit = status["value"] * (1 + rules["po_overbilling_tolerance_pct"] / 100)
            st.check("PO balance", "pass" if after <= limit else "fail",
                     f"PO {inr(status['value'])} · billed before {inr(status['billed'])} · this invoice {inr(sub)} → {inr(after)} "
                     f"({after / status['value']:.0%} of PO)")
            if after > limit or line_over:
                over_amt = round(after - status["value"], 2)
                within = max(0.0, round(status["remaining"], 2))
                tax_ratio = (ex["total"] / sub) if sub and ex.get("total") else 1
                approvable = round(within * tax_ratio, 2)
                extra = ""
                over_rows = [r for r in rows if r.get("over_qty")]
                if over_rows:
                    r0 = over_rows[0]
                    u = r0['po_line']['unit']
                    extra = (f" {plural(r0['po_line']['ordered_qty'], u)} ordered, {plural(r0['po_line']['billed_qty'], u)} already billed, "
                             f"this invoice bills {plural(r0['invoice']['quantity'], u)} → {plural(r0['over_qty'], u)} over.")
                if status["remaining"] <= 0:
                    run.add("amounts", "hold", "over_po", "po_exhausted",
                            f"{po['po_number']} is already fully billed ({inr(status['billed'])} of {inr(status['value'])}); "
                            f"nothing on this invoice is covered by the PO.", over_amount=sub, approvable=0)
                    approvable = 0.0
                elif status["billed"] > 0:
                    run.add("amounts", "hold", "over_po", "over_po_cumulative",
                            f"Together with {inr(status['billed'])} already billed, this invoice takes {po['po_number']} to {inr(after)} — "
                            f"{inr(over_amt)} over the PO value of {inr(status['value'])}.{extra} "
                            f"{inr(within)} (+GST = {inr(approvable)}) is within the PO and can be released; the rest needs a PO amendment.",
                            over_amount=over_amt, approvable=approvable)
                else:
                    run.add("amounts", "hold", "over_po", "over_po",
                            f"Invoice value {inr(sub)} exceeds the PO value {inr(status['value'])} by {inr(over_amt)}.{extra}",
                            over_amount=over_amt, approvable=approvable)
            if ex.get("total") and ex["total"] > rules["controller_approval_above"]:
                run.add("amounts", "hold", "approval_limit", "approval_limit",
                        f"Total {inr(ex['total'])} is above the {inr(rules['controller_approval_above'])} auto-approval limit; needs financial controller sign-off.")
            pv = [r for r in rows if "price_variance_pct" in r]
            if pv:
                worst = max(pv, key=lambda r: abs(r["price_variance_pct"]))
                st.check("Unit prices match PO", "pass" if abs(worst["price_variance_pct"]) <= rules["unit_price_tolerance_pct"] else "fail",
                         f"{len(pv)} line(s) · largest variance {worst['price_variance_pct']:+.2f}% (tolerance ±{rules['unit_price_tolerance_pct']:g}%)")
            st.check("Quantities within PO", "fail" if line_over else "pass",
                     "Over the ordered quantity" if line_over else "All lines within ordered quantity")
            st.data = {"po": status, "rows": rows, "po_description": po["description"]}
            st.summary = "Matches the PO within tolerance" if not run.stage_findings.get("amounts") else \
                f"{len(run.stage_findings['amounts'])} variance(s) against {po['po_number']}"
        else:
            st.check("Compare with PO", "info", "Skipped — no PO matched")
            st.summary = "Skipped — no PO"
        ctx["consumption"] = consumption

    # 9 ---------------------------------------------------------------- decision
    with run.stage("decision") as st:
        sev = [f["severity"] for f in run.findings]
        decision = "REJECT" if "reject" in sev else "HOLD" if "hold" in sev else "APPROVE"
        blocking = [f for f in run.findings if f["severity"] in ("reject", "hold")]
        blocking.sort(key=lambda f: 0 if f["severity"] == "reject" else 1)
        cats = sorted({f["category"] for f in blocking})
        vendor_name = vendor["name"] if vendor else (ex.get("vendor_name") or "Unknown vendor")

        if decision == "APPROVE":
            approvable = ex.get("total")
            due = ex.get("due_date") or ((date.fromisoformat(ex["invoice_date"]) + timedelta(days=vendor["payment_terms_days"])).isoformat()
                                        if ex.get("invoice_date") and vendor else None)
            headline = f"Pay {inr(ex.get('total'))} to {vendor_name}{(' by ' + nice_date(due)) if due else ''}"
            actions = [f"Post to ledger against {po['po_number']}" if po else "Post to ledger",
                       f"Schedule payment to {vendor['bank']['bank_name']} {ending(vendor['bank']['account_number'])} (account on file)" if vendor else ""]
        elif decision == "REJECT":
            approvable = 0.0
            ex["_codes"] = [f["code"] for f in blocking]
            headline = short_reason(blocking[0], ex, sum(1 for f in blocking if f["severity"] == "reject"))
            actions = []
            if any(f["code"] in ("duplicate_invoice", "duplicate_file") for f in blocking):
                actions.append("Do not pay; link to the original invoice")
            if any(f["code"] == "not_an_invoice" for f in blocking):
                actions.append("Route to a person: the document may be a statement, quote or something else")
            elif any(f["code"] == "unknown_vendor" for f in blocking):
                actions.append("Send vendor the onboarding link")
            if any(f["code"] == "vendor_blocked" for f in blocking):
                actions.append("Escalate to the vendor owner if this service was genuinely received")
        else:
            # Partial release is only offered when going over the PO is the *only* problem.
            if not (approvable and all(f["category"] == "over_po" for f in blocking)):
                approvable = 0.0
            ex["_codes"] = [f["code"] for f in blocking]
            nb = len(blocking) - (1 if {"missing_invoice_number", "missing_invoice_date"} <= set(ex["_codes"]) else 0)
            headline = short_reason(blocking[0], ex, nb)
            actions = []
            if "bank_change" in cats:
                actions += [f"Block payment; call {vendor['contact']} on {vendor['phone']} (number on file) to verify",
                            "Ask for a signed bank-change letter + cancelled cheque"]
            if "over_po" in cats:
                actions += [f"Release {inr(approvable)} now (within PO)" if approvable else "Hold full amount",
                            f"Ask procurement to amend {po['po_number']} or confirm the extra trips"]
            if "price_variance" in cats:
                actions.append("Ask the buyer to approve the price change or request a credit note")
            if "missing_info" in cats or "tax" in cats:
                actions.append("Email vendor for a corrected invoice")
            if "po_match" in cats:
                actions.append("Ask the requester which PO this belongs to")
            if "duplicate" in cats:
                actions.append("Compare against the earlier invoice before paying")
            if "vendor_identity" in cats:
                actions.append("Verify vendor GSTIN on the GST portal")

        needs_vendor = {"missing_invoice_number", "missing_invoice_date", "missing_total", "wrong_tax_type",
                        "buyer_gstin_mismatch", "arithmetic_mismatch", "tax_math_mismatch", "bank_changed"}
        email = None
        if vendor and decision == "HOLD" and any(f["code"] in needs_vendor for f in blocking):
            email = vendor_email(vendor, ex, run.findings)

        # confidence: how sure are we about the *inputs* to this decision
        conf = 1.0
        if ctx["doc"]["method"] == "ocr":
            conf *= max(0.6, ctx["doc"].get("ocr_confidence") or 0.6) ** 0.5
        elif ctx["doc"]["method"] == "image":
            conf *= 0.95  # scan read by vision; values can't be traced to a text layer
        if ctx.get("po_method") == "inferred":
            conf *= ctx.get("po_conf", 0.8)
        if any(f["code"] == "ungrounded" for f in run.findings):
            conf *= 0.7
        if ctx.get("vendor") is None:
            conf *= 0.8
        conf = round(conf, 3)

        st.check("Decision rule", "info", "Any reject finding → REJECT · any hold finding → HOLD · otherwise APPROVE")
        st.check("Outcome", {"APPROVE": "pass", "HOLD": "warn", "REJECT": "fail"}[decision],
                 f"{decision} · {len(blocking)} blocking finding(s) · {conf:.0%} confidence in inputs")
        st.summary = headline
        result = {
            "decision": decision, "headline": headline, "confidence": conf,
            "reasons": [{"severity": f["severity"], "category": CATEGORY_LABELS.get(f["category"], f["category"]),
                         "code": f["code"], "text": f["text"], "stage": f["stage"]} for f in blocking],
            "notes": [{"severity": f["severity"], "text": f["text"], "stage": f["stage"]}
                      for f in run.findings if f["severity"] in ("warn", "info")],
            "categories": [CATEGORY_LABELS.get(c, c) for c in cats],
            "approvable_amount": approvable, "total": ex.get("total"),
            "actions": [a for a in actions if a], "vendor_email": email,
            "vendor": {"id": vendor["id"], "name": vendor["name"]} if vendor else {"id": None, "name": vendor_name},
            "po_number": po["po_number"] if po else None, "po_method": ctx.get("po_method"),
            "engine": ctx["engine"], "read_method": ctx["doc"]["method"], "extracted": ex,
        }
        st.data = {"result": {k: result[k] for k in ("decision", "headline", "approvable_amount", "actions", "confidence")}}
    return result


def _normalise(raw: dict) -> dict:
    ex = dict(raw)
    known = [v["gstin"] for v in VENDORS]
    g = repair_gstin(raw.get("vendor_gstin"), known)
    ex["raw_vendor_gstin"] = raw.get("vendor_gstin")
    ex["vendor_gstin"] = g["value"]
    ex["gstin_check"] = {"valid": g["valid"], "reason": g["reason"], "state": g.get("state")}
    if g.get("repaired"):
        ex["gstin_repair"] = {"original": g["original"]}
    ex["vendor_state"] = g.get("state")
    bg = raw.get("buyer_gstin")
    if bg:
        bgr = repair_gstin(bg, [COMPANY["gstin"]])
        ex["buyer_gstin"] = bgr["value"]
    ex["invoice_number"] = (raw.get("invoice_number") or "").strip() or None
    ex["invoice_date"] = parse_date(raw.get("invoice_date"))
    ex["due_date"] = parse_date(raw.get("due_date"))
    ex["po_number"] = norm_po(raw.get("po_reference"))
    items = []
    for it in raw.get("line_items") or []:
        q, r, a = money(it.get("quantity")), money(it.get("unit_price")), money(it.get("amount"))
        if a is None and q is not None and r is not None:
            a = round(q * r, 2)
        items.append({"description": (it.get("description") or "").strip(), "hsn_sac": it.get("hsn_sac"),
                      "quantity": q, "unit": it.get("unit"), "unit_price": r, "amount": a})
    ex["line_items"] = items
    ex["subtotal"] = money(raw.get("subtotal"))
    ex["taxes"] = [{"type": (t.get("type") or "").upper(), "rate": money(t.get("rate")), "amount": money(t.get("amount"))}
                   for t in raw.get("taxes") or []]
    ex["tax_total"] = round(sum(t["amount"] or 0 for t in ex["taxes"]), 2) if ex["taxes"] else 0.0
    ex["total"] = money(raw.get("total"))
    b = raw.get("bank")
    if b:
        ifsc = repair_ifsc(b.get("ifsc"))
        ex["ifsc_repaired"] = bool(b.get("ifsc")) and ifsc != re.sub(r"[^A-Z0-9]", "", (b.get("ifsc") or "").upper())
        ex["bank"] = {**b, "ifsc": ifsc, "account_number": digits(b.get("account_number")) or None}
    return ex



def _persist(run, result, duration, ts):
    ex = result["extracted"]
    ctx = run.ctx
    db.execute("""UPDATE runs SET status='done', finished_at=?, decision=?, headline=?, vendor_id=?, vendor_name=?,
                  invoice_number=?, invoice_date=?, po_number=?, total=?, approvable_amount=?, engine=?, duration_ms=?,
                  confidence=?, categories=?, result=?, file_hash=? WHERE id=?""",
               (ts or now_iso(), result["decision"], result["headline"], result["vendor"]["id"], result["vendor"]["name"],
                ex.get("invoice_number"), ex.get("invoice_date"), result["po_number"], ex.get("total"),
                result["approvable_amount"], result["engine"], duration, result["confidence"],
                db.dumps(result["categories"]), db.dumps(result), ctx["file_hash"], run.id))
    # The ledger remembers every invoice that wasn't rejected (for duplicate checks).
    if result["decision"] != "REJECT" and result["vendor"]["id"]:
        db.execute("""INSERT OR REPLACE INTO ledger(run_id, vendor_id, invoice_number, norm_number, core_number, invoice_date,
                      po_number, subtotal, total, decision, line_sig, file_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (run.id, result["vendor"]["id"], ex.get("invoice_number"), norm_invoice_number(ex.get("invoice_number")),
                    core_invoice_number(ex.get("invoice_number")), ex.get("invoice_date"), result["po_number"],
                    ex.get("subtotal"), ex.get("total"), result["decision"], _line_sig(ex["line_items"]), ctx["file_hash"]))
    # Only approved invoices consume PO balance.
    if result["decision"] == "APPROVE" and result["po_number"]:
        for c in ctx.get("consumption", []):
            db.execute("INSERT INTO po_consumption(run_id, po_number, line_idx, quantity, amount) VALUES (?,?,?,?,?)",
                       (run.id, result["po_number"], c["line_idx"], c["quantity"], c["amount"]))
