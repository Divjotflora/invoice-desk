"""Offline, rule-based invoice extractor.

This is the fallback engine: it runs with no API key and no network. It is
label-driven (it knows the common ways Indian invoices label each field) and
detects line items arithmetically — any row ending in qty, rate, amount where
qty x rate ~= amount. It is deliberately conservative: if it can't find a field
it returns None rather than guessing, and the validation stage catches the gap.
"""
import re

from .normalize import money

LABELS = {
    "invoice_number": [r"Invoice\s*(?:No\.?|Number|#)", r"Bill\s*No\.?", r"Inv\.?\s*No\.?"],
    "invoice_date": [r"Invoice\s*Date", r"Bill\s*Date", r"Issued(?:\s*on)?", r"(?<![A-Za-z])Date"],
    "due_date": [r"Due\s*Date", r"(?<![A-Za-z])Due(?!\s*\()"],
    "po_reference": [r"P\.?O\.?\s*(?:Ref\.?|No\.?|Number|#)", r"Your\s*Order\s*No\.?", r"Purchase\s*Order(?:\s*No\.?)?", r"Order\s*Ref\.?"],
}
ALL_LABEL_RE = re.compile("|".join(p for ps in LABELS.values() for p in ps), re.I)

SUBTOTAL_LABELS = [r"Taxable\s*Value", r"Sub\s*-?\s*Total", r"^\s*Total(?!\s*(?:Due|Payable|Amount))"]
TOTAL_LABELS = [r"Grand\s*Total", r"Amount\s*Payable", r"Total\s*Due", r"Net\s*Amount", r"Total\s*Amount", r"Invoice\s*Total"]
NUM = r"-?[\d,]+\.\d{2}"
GSTIN_RE = re.compile(r"\b(\d{2}[A-Z0-9]{10,12}Z[A-Z0-9])\b")
GSTIN_LOOSE = re.compile(r"GSTIN[:\s]*([0-9A-Z]{14,16})")


def _clean_lines(text: str):
    return [ln for ln in text.splitlines()]


def _value_after(lines, label_pat):
    """Value on the same line after the label, or (column layout) directly below it."""
    rx = re.compile(label_pat, re.I)
    for i, ln in enumerate(lines):
        m = rx.search(ln)
        if not m:
            continue
        rest = ln[m.end():]
        rest_clean = re.sub(r"^\s*[:#\-]?\s*", "", rest)
        # stop at the next label on the same line or at a wide gap
        nxt = ALL_LABEL_RE.search(rest_clean)
        candidate = rest_clean[: nxt.start()] if nxt else rest_clean
        candidate = re.split(r"\s{3,}", candidate.strip())[0].strip() if candidate.strip() else ""
        if candidate and not ALL_LABEL_RE.match(candidate):
            return candidate
        # column layout: look at the next non-empty line, same horizontal position
        for j in range(i + 1, min(i + 3, len(lines))):
            below = lines[j]
            if not below.strip():
                continue
            seg = below[m.start():] if len(below) > m.start() else ""
            seg = re.split(r"\s{3,}", seg.strip())[0].strip() if seg.strip() else ""
            if seg:
                return seg
            break
    return None


def _first(lines, pats):
    for p in pats:
        v = _value_after(lines, p)
        if v:
            return v
    return None


def _amount_for(lines, pats):
    for p in pats:
        rx = re.compile(p + r".*?(" + NUM + r")\s*$", re.I)
        for ln in lines:
            m = rx.search(ln)
            if m:
                return money(m.group(1))
    return None


def _line_items(lines):
    items = []
    for ln in lines:
        toks = ln.split()
        nums = []
        # walk from the right collecting tokens
        if len(toks) < 4:
            continue
        a = money(toks[-1]) if re.fullmatch(NUM, toks[-1]) else None
        r = money(toks[-2]) if re.fullmatch(NUM, toks[-2]) else None
        if a is None or r is None:
            continue
        idx = len(toks) - 3
        unit = None
        if idx >= 0 and re.fullmatch(r"[A-Za-z]{1,6}\.?", toks[idx]):
            unit = toks[idx]
            idx -= 1
        if idx < 1 or not re.fullmatch(r"[\d,]+(\.\d+)?", toks[idx]):
            continue
        q = money(toks[idx])
        if q is not None and abs(q * r - a) > max(1.0, 0.005 * a) and re.fullmatch(r"\d{1,3}\.\d{3}", toks[idx]):
            # OCR often reads a thousands comma as a dot ("10.000"); accept the fix only if the maths then works
            q_fixed = money(toks[idx].replace(".", ""))
            if abs(q_fixed * r - a) <= max(1.0, 0.005 * a):
                q = q_fixed
        if q is None or abs(q * r - a) > max(1.0, 0.005 * a):
            continue
        idx -= 1
        hsn = None
        if idx >= 1 and re.fullmatch(r"\d{4}|\d{6}|\d{8}", toks[idx]) and not (1990 <= int(toks[idx]) <= 2099):
            hsn = toks[idx]
            idx -= 1
        desc_toks = toks[: idx + 1]
        if desc_toks and re.fullmatch(r"\d{1,3}\.?", desc_toks[0]):
            desc_toks = desc_toks[1:]  # serial number
        desc = " ".join(desc_toks).strip(" -:")
        if not desc or ALL_LABEL_RE.match(desc):
            continue
        items.append({"description": desc, "hsn_sac": hsn, "quantity": q, "unit": unit,
                      "unit_price": r, "amount": a})
    return items


def _taxes(text):
    out = []
    for m in re.finditer(r"\b(CGST|SGST|UTGST|IGST)\s*@?\s*(\d+(?:\.\d+)?)\s*%\s+(" + NUM + r")", text, re.I):
        out.append({"type": m.group(1).upper(), "rate": float(m.group(2)), "amount": money(m.group(3))})
    return out


def _bank(text):
    acct = re.search(r"(?:A/c\.?\s*(?:No\.?)?|Account(?:\s*No\.?)?|Acct\.?)\s*[:.]?\s*([0-9][0-9 ]{7,22}[0-9])", text, re.I)
    ifsc = re.search(r"IFSC(?:\s*Code)?\s*[:.]?\s*([A-Z]{4}[0OD][A-Z0-9]{6})", text)
    name = re.search(r"(HDFC Bank|ICICI Bank|Axis Bank|Kotak Mahindra Bank|State Bank of India|Yes Bank|Canara Bank|"
                     r"Punjab National Bank|Bank of Baroda|IndusInd Bank|IDFC First Bank|Federal Bank|Union Bank of India|"
                     r"Bank of India|Indian Bank|RBL Bank|[A-Z][A-Za-z]+ (?:Co-operative |Cooperative )?Bank)", text, re.I)
    holder = re.search(r"(?:Account\s*Name|Beneficiary)\s*:\s*(.+)", text)
    if not (acct or ifsc):
        return None
    bank_name = name.group(1).strip() if name else None
    return {
        "bank_name": bank_name,
        "account_number": re.sub(r"\s", "", acct.group(1)) if acct else None,
        "ifsc": ifsc.group(1) if ifsc else None,
        "account_name": holder.group(1).strip() if holder else None,
    }


def _vendor_name(lines):
    for ln in lines:
        s = re.sub(r"\s+", " ", ln).strip()
        s = re.sub(r"\b(TAX\s+INVOICE|INVOICE|FREIGHT\s+BILL)\b", "", s, flags=re.I).strip()
        if len(s) >= 4 and re.search(r"[A-Za-z]{3}", s):
            return s
    return None


def _gstins(text, buyer_gstin):
    found = []
    for m in GSTIN_LOOSE.finditer(text):
        found.append(m.group(1))
    for m in GSTIN_RE.finditer(text):
        if m.group(1) not in found:
            found.append(m.group(1))
    vendor = next((g for g in found if g != buyer_gstin), None)
    buyer = next((g for g in found if g == buyer_gstin), None)
    if buyer is None:
        bm = re.search(r"(?:Buyer|Bill(?:ed)?\s*To|Customer)[^\n]*?GSTIN[:\s]*([0-9A-Z]{15})", text, re.I)
        buyer = bm.group(1) if bm else None
    return vendor, buyer


def _notes(lines):
    keys = re.compile(r"(new|changed?|moved|update).{0,40}(bank|account)|(bank|account).{0,40}(new|changed?|moved|update)", re.I)
    return " ".join(ln.strip() for ln in lines if keys.search(ln)) or None


def extract(text: str, buyer_gstin: str) -> dict:
    lines = _clean_lines(text)
    vendor_gstin, buyer = _gstins(text, buyer_gstin)
    inv_no = _first(lines, LABELS["invoice_number"])
    if inv_no:
        inv_no = inv_no.split()[0].strip(".,;:")
        if len(inv_no) < 3 or not re.search(r"\d", inv_no):  # real invoice numbers carry a serial
            inv_no = None
    po = _first(lines, LABELS["po_reference"])
    if po and not re.search(r"\d{3,}", po):
        po = None
    items = _line_items(lines)
    taxes = _taxes(text)
    subtotal = _amount_for(lines, SUBTOTAL_LABELS)
    total = _amount_for(lines, TOTAL_LABELS)
    return {
        "vendor_name": _vendor_name(lines),
        "vendor_gstin": vendor_gstin,
        "buyer_gstin": buyer,
        "invoice_number": inv_no,
        "invoice_date": _first(lines, LABELS["invoice_date"]),
        "due_date": _first(lines, LABELS["due_date"]),
        "po_reference": po,
        "currency": "INR",
        "line_items": items,
        "subtotal": subtotal,
        "taxes": taxes,
        "total": total,
        "bank": _bank(text),
        "notes": _notes(lines),
    }
