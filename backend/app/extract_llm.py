"""Gemini-based extraction: the PDF itself (text or scanned image) is sent to a
multimodal model with a strict JSON contract. The model only *reads* the
invoice — every judgement (matching, tolerances, decisions) happens in
deterministic code afterwards, so the decision is explainable and repeatable.
"""
import base64
import json
import os
import re
import time

import httpx

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# flash-lite has its own (larger) free-tier quota, so it is the first fallback when flash is rate-limited
DEFAULT_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-flash-latest", "gemini-flash-lite-latest"]

PROMPT = """You are an accounts-payable data extraction system. Read the attached vendor invoice
and return ONLY a JSON object with exactly these keys:

{
  "vendor_name": string|null,          // the SELLER issuing the invoice (not the buyer / bill-to)
  "vendor_gstin": string|null,         // seller's 15-char GSTIN
  "buyer_gstin": string|null,          // bill-to party's GSTIN
  "invoice_number": string|null,       // exactly as printed
  "invoice_date": string|null,         // as printed, e.g. "24-11-2026" or "26 Nov 2026"
  "due_date": string|null,
  "po_reference": string|null,         // purchase order / "your order no." if printed anywhere, else null
  "currency": string,                  // ISO code, default "INR"
  "line_items": [ {"description": string, "hsn_sac": string|null, "quantity": number,
                   "unit": string|null, "unit_price": number, "amount": number} ],
  "subtotal": number|null,             // taxable value before GST
  "taxes": [ {"type": "CGST"|"SGST"|"IGST"|"UTGST"|"CESS", "rate": number, "amount": number} ],
  "total": number|null,                // final amount payable
  "bank": {"bank_name": string|null, "account_number": string|null, "ifsc": string|null,
           "account_name": string|null} | null,
  "notes": string|null                 // any remarks about changed bank details, revised/duplicate copies, credit notes, etc.
}

Rules:
- Numbers must be plain JSON numbers (no commas, no currency symbols). Indian grouping like 1,53,300.00 means 153300.00.
- NEVER invent values. If a field is not printed on the invoice, use null. Do not infer a PO number.
- Copy identifiers (invoice number, GSTIN, account number, IFSC) character-for-character.
- If the image is a scan, read carefully; a GSTIN is 15 characters and an IFSC is 11 characters with '0' as the 5th character.
Return JSON only, no markdown."""


class LLMError(Exception):
    pass


def _key():
    # tolerate stray whitespace / quotes from copy-pasting the key into a hosting dashboard
    return (os.environ.get("GEMINI_API_KEY") or "").strip().strip('"').strip("'").strip()


def _err(r):
    try:
        return r.json()["error"]["message"][:160]
    except Exception:
        return r.text[:160]


def available() -> bool:
    return bool(_key())


def model_list():
    env = os.environ.get("GEMINI_MODEL")
    return [env] + [m for m in DEFAULT_MODELS if m != env] if env else DEFAULT_MODELS


def _parse_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group())
        raise


def extract(pdf_bytes: bytes, ocr_text: str | None = None, timeout: float = 40.0) -> dict:
    """Returns {'data': {...}, 'model': str, 'latency_ms': int, 'usage': {...}}."""
    key = _key()
    if not key:
        raise LLMError("GEMINI_API_KEY is not set")
    parts = [{"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(pdf_bytes).decode()}},
             {"text": PROMPT}]
    if ocr_text:
        parts.append({"text": "For reference, OCR text of the same page (may contain OCR errors):\n" + ocr_text[:6000]})
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    last_err = None
    for model in model_list():
        t0 = time.time()
        try:
            r = httpx.post(API.format(model=model), json=body, timeout=timeout,
                           headers={"x-goog-api-key": key, "Content-Type": "application/json"})
        except httpx.HTTPError as e:
            last_err = f"{model}: network error {e.__class__.__name__}"
            continue
        if r.status_code == 404:
            last_err = f"{model}: model not available"
            continue
        if r.status_code == 429:
            last_err = f"{model}: rate limited (429)"
            continue
        if r.status_code >= 400:
            last_err = f"{model}: HTTP {r.status_code} — {_err(r)}"
            if r.status_code in (400, 401, 403):
                break  # bad key / bad request: trying other models won't help
            continue
        payload = r.json()
        try:
            text = "".join(p.get("text", "") for p in payload["candidates"][0]["content"]["parts"])
            data = _parse_json(text)
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            last_err = f"{model}: unparseable response ({e.__class__.__name__})"
            continue
        usage = payload.get("usageMetadata", {})
        return {"data": data, "model": model, "latency_ms": int((time.time() - t0) * 1000),
                "usage": {"input_tokens": usage.get("promptTokenCount"), "output_tokens": usage.get("candidatesTokenCount")}}
    raise LLMError(last_err or "no model succeeded")


def ping() -> dict:
    """Cheap connectivity check used by the Settings screen."""
    key = _key()
    if not key:
        return {"ok": False, "detail": "No GEMINI_API_KEY configured — using the offline extractor."}
    body = {"contents": [{"role": "user", "parts": [{"text": "Reply with the single word OK."}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 5}}
    errs = []
    for model in model_list():
        try:
            r = httpx.post(API.format(model=model), json=body, timeout=20,
                           headers={"x-goog-api-key": key})
            if r.status_code == 200:
                return {"ok": True, "detail": f"Connected — {model}", "model": model}
            errs.append(f"{model}: HTTP {r.status_code} — {_err(r)}")
            if r.status_code in (400, 401, 403):
                break
        except httpx.HTTPError as e:
            errs.append(f"{model}: {e.__class__.__name__}")
    return {"ok": False, "detail": "; ".join(errs)}
