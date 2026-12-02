"""Turn an uploaded file into text: the PDF text layer when present, OCR otherwise."""
import io
import shutil

import pdfplumber
import pypdfium2 as pdfium
from PIL import Image

try:
    import pytesseract
    HAS_TESSERACT = shutil.which("tesseract") is not None
except ImportError:  # pragma: no cover
    HAS_TESSERACT = False

MIN_TEXT_CHARS = 40


def page_count(pdf_bytes: bytes) -> int:
    return len(pdfium.PdfDocument(pdf_bytes))


def render_preview(pdf_bytes: bytes, width: int = 900) -> bytes:
    doc = pdfium.PdfDocument(pdf_bytes)
    page = doc[0]
    scale = width / page.get_width()
    img = page.render(scale=scale).to_pil().convert("RGB")
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def image_to_pdf(img_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    out = io.BytesIO()
    img.save(out, format="PDF", resolution=200)
    return out.getvalue()


def text_layer(pdf_bytes: bytes) -> str:
    parts = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for p in pdf.pages:
            parts.append(p.extract_text(layout=True) or "")
    # trim the trailing whitespace that layout mode pads with
    lines = [ln.rstrip() for ln in "\n".join(parts).splitlines()]
    return "\n".join(lines).strip("\n")


def ocr(pdf_bytes: bytes) -> dict:
    """One Tesseract pass per page: word boxes + confidences, rebuilt into lines.
    (Calling image_to_string and image_to_data separately would OCR every page twice.)"""
    if not HAS_TESSERACT:
        return {"text": "", "confidence": 0.0, "error": "Tesseract is not installed"}
    doc = pdfium.PdfDocument(pdf_bytes)
    texts, confs = [], []
    for page in doc:
        # 200 dpi: same accuracy on our scans, ~40% faster than 300 on a small server
        img = page.render(scale=200 / 72).to_pil().convert("L")
        d = pytesseract.image_to_data(img, config="--psm 6", output_type=pytesseract.Output.DICT)
        lines = {}
        for i, word in enumerate(d["text"]):
            if not word.strip():
                continue
            key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
            lines.setdefault(key, []).append(word)
            c = float(d["conf"][i])
            if c >= 0:
                confs.append(c)
        texts.append("\n".join(" ".join(ws) for _, ws in sorted(lines.items())))
    conf = sum(confs) / len(confs) / 100 if confs else 0.0
    return {"text": "\n".join(texts).strip(), "confidence": round(conf, 3), "error": None}


def read_document(pdf_bytes: bytes, run_ocr: bool = True) -> dict:
    """Returns {'method': 'text_layer'|'ocr'|'image', 'text', 'chars', 'ocr_confidence'}.
    'image' = scanned, OCR deliberately skipped (a vision model will read the page instead)."""
    txt = text_layer(pdf_bytes)
    if len(txt.replace(" ", "").replace("\n", "")) >= MIN_TEXT_CHARS:
        return {"method": "text_layer", "text": txt, "chars": len(txt), "ocr_confidence": None}
    if not run_ocr:
        return {"method": "image", "text": "", "chars": 0, "ocr_confidence": None}
    o = ocr(pdf_bytes)
    return {"method": "ocr", "text": o["text"], "chars": len(o["text"]),
            "ocr_confidence": o["confidence"], "error": o["error"]}
