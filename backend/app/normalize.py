"""Parsing and normalisation helpers shared by both extraction engines."""
import re
from datetime import date, datetime

from . import gstin as gst

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

# Characters OCR commonly confuses
OCR_DIGIT = {"O": "0", "D": "0", "Q": "0", "I": "1", "L": "1", "Z": "2", "S": "5", "B": "8", "G": "6"}
OCR_ALPHA = {v: k for k, v in {"O": "0", "I": "1", "Z": "2", "S": "5", "B": "8", "G": "6"}.items()}


def money(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = str(v).replace("₹", "").replace("Rs.", "").replace("Rs", "").replace("INR", "")
    s = s.replace(",", "").replace(" ", "").strip()
    m = re.search(r"-?\d+(\.\d+)?", s)
    return round(float(m.group()), 2) if m else None


def parse_date(v) -> str | None:
    """Return ISO yyyy-mm-dd. Indian invoices are day-first."""
    if not v:
        return None
    s = str(v).strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        return _iso(y, mo, d)
    m = re.match(r"^(\d{1,2})[\-/.](\d{1,2})[\-/.](\d{2,4})$", s)
    if m:
        d, mo, y = map(int, m.groups())
        y = y + 2000 if y < 100 else y
        return _iso(y, mo, d)
    m = re.match(r"^(\d{1,2})\s*[\- ]?\s*([A-Za-z]{3,9})[\-, ]*\s*(\d{4})$", s)
    if m:
        d, mon, y = m.groups()
        mo = MONTHS.get(mon[:3].lower())
        return _iso(int(y), mo, int(d)) if mo else None
    m = re.match(r"^([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})$", s)
    if m:
        mon, d, y = m.groups()
        mo = MONTHS.get(mon[:3].lower())
        return _iso(int(y), mo, int(d)) if mo else None
    return None


def _iso(y, mo, d):
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def days_between(a: str, b: str) -> int:
    return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).days)


def norm_invoice_number(s: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def core_invoice_number(s: str | None) -> str:
    """The running serial inside an invoice number: INV-2026-0042 and INV/26/42 -> '42'."""
    nums = re.findall(r"\d+", s or "")
    if not nums:
        return ""
    return nums[-1].lstrip("0") or "0"


def norm_po(s: str | None) -> str | None:
    if not s:
        return None
    m = re.search(r"(\d{3,6})", str(s))
    return f"PO-{m.group(1)}" if m else None


def repair_gstin(raw: str | None, known: list[str] | None = None) -> dict:
    """Validate a GSTIN; if it fails, try OCR-style repairs and keep one that passes the checksum."""
    if not raw:
        return {"value": None, **gst.validate(None), "repaired": False}
    g = re.sub(r"[^A-Z0-9]", "", raw.upper())
    res = gst.validate(g)
    if res["valid"]:
        return {"value": g, **res, "repaired": False}
    candidates = set()
    if len(g) == 16:  # one extra character inserted
        candidates |= {g[:i] + g[i + 1:] for i in range(16)}
    if len(g) == 14:  # one dropped character: try inserting Z at position 13
        candidates.add(g[:13] + "Z" + g[13:])
    base = [g] + list(candidates)
    for c in list(base):
        if len(c) != 15:
            continue
        chars = list(c)
        # positions that must be digits / letters per the GSTIN pattern
        for i in list(range(0, 2)) + list(range(7, 11)):
            chars[i] = OCR_DIGIT.get(chars[i], chars[i])
        for i in list(range(2, 7)) + [11]:
            chars[i] = OCR_ALPHA.get(chars[i], chars[i])
        chars[13] = "Z" if chars[13] in "Z2" else chars[13]
        candidates.add("".join(chars))
    valid = [c for c in candidates if len(c) == 15 and gst.validate(c)["valid"]]
    if known and len(valid) > 1:
        in_master = [c for c in valid if c in known]
        valid = in_master or valid
    if len(valid) == 1:
        fixed = valid[0]
        return {"value": fixed, **gst.validate(fixed), "repaired": True, "original": g}
    return {"value": g, **res, "repaired": False}


def repair_ifsc(raw: str | None) -> str | None:
    if not raw:
        return None
    s = re.sub(r"[^A-Z0-9]", "", raw.upper())
    if len(s) != 11:
        return s
    # IFSC: 4 letters + '0' + 6 alphanumerics. OCR often reads the 0 as O.
    return s[:4] + "0" + s[5:] if s[4] in "O0D" else s


def digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def mask_account(acct: str | None) -> str:
    d = digits(acct)
    return ("•" * max(0, len(d) - 4) + d[-4:]) if d else "—"


def inr(x: float | None) -> str:
    if x is None:
        return "—"
    neg = x < 0
    whole, frac = f"{abs(x):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups) + "," + tail
    return ("-" if neg else "") + "₹" + whole + "." + frac
