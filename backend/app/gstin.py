"""GSTIN (Indian GST registration number) validation.

Format: 2-digit state code + 10-char PAN + entity code + 'Z' + checksum.
The checksum is a mod-36 scheme over the first 14 characters.
"""
import re

CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

STATE_CODES = {
    "07": "Delhi", "09": "Uttar Pradesh", "24": "Gujarat", "27": "Maharashtra",
    "29": "Karnataka", "32": "Kerala", "33": "Tamil Nadu", "36": "Telangana",
    "06": "Haryana", "19": "West Bengal",
}


def checksum_char(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        val = CHARS.index(ch)
        factor = 1 if i % 2 == 0 else 2
        prod = val * factor
        total += prod // 36 + prod % 36
    return CHARS[(36 - total % 36) % 36]


def make_gstin(state: str, pan: str, entity: str = "1") -> str:
    base = f"{state}{pan}{entity}Z"
    return base + checksum_char(base)


def validate(gstin: str | None) -> dict:
    """Return {'valid': bool, 'reason': str, 'state': str|None}."""
    if not gstin:
        return {"valid": False, "reason": "No GSTIN found on invoice", "state": None}
    g = re.sub(r"\s", "", gstin.upper())
    if len(g) != 15:
        return {"valid": False, "reason": f"GSTIN must be 15 characters (got {len(g)})", "state": None}
    if not GSTIN_RE.match(g):
        return {"valid": False, "reason": "GSTIN does not follow the state+PAN+entity+Z+check pattern", "state": None}
    if checksum_char(g[:14]) != g[14]:
        return {"valid": False, "reason": "GSTIN checksum digit is wrong (likely a typo or a made-up number)", "state": STATE_CODES.get(g[:2])}
    return {"valid": True, "reason": "Format and checksum valid", "state": STATE_CODES.get(g[:2], f"State {g[:2]}")}
