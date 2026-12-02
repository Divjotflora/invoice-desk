"""Generate realistic test invoice PDFs for the AP pipeline.

Four deliberately different vendor layouts (different labels, column orders,
tax presentation) so extraction can't rely on a single template, plus one
'scanned' invoice that has no text layer at all.

Usage: python scripts/make_invoices.py
"""
import io
import json
import random
from pathlib import Path

from PIL import Image, ImageFilter, ImageEnhance
import pypdfium2 as pdfium
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "backend" / "data"
VENDORS = {v["id"]: v for v in json.loads((DATA / "vendors.json").read_text())}
COMPANY = json.loads((DATA / "company.json").read_text())
W, H = A4


# ---------- helpers ----------
def inr(x: float) -> str:
    """Indian digit grouping: 1234567.5 -> 12,34,567.50"""
    neg = x < 0
    s = f"{abs(x):.2f}"
    whole, frac = s.split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups) + "," + tail
    return ("-" if neg else "") + whole + "." + frac


ONES = "Zero One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve Thirteen Fourteen Fifteen Sixteen Seventeen Eighteen Nineteen".split()
TENS = "_ _ Twenty Thirty Forty Fifty Sixty Seventy Eighty Ninety".split()


def _two(n):
    return ONES[n] if n < 20 else TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])


def _three(n):
    h, r = divmod(n, 100)
    out = []
    if h:
        out.append(ONES[h] + " Hundred")
    if r:
        out.append(_two(r))
    return " ".join(out)


def words(amount: float) -> str:
    n = int(round(amount))
    parts = []
    for div, name in [(10**7, "Crore"), (10**5, "Lakh"), (1000, "Thousand")]:
        q, n = divmod(n, div)
        if q:
            parts.append(f"{_three(q) if q < 1000 else words(q)} {name}")
    if n:
        parts.append(_three(n))
    return "Rupees " + " ".join(parts) + " Only"


def compute(spec):
    lines = []
    for d, hsn, q, u, r in spec["lines"]:
        lines.append({"desc": d, "hsn": hsn, "qty": q, "unit": u, "rate": r, "amt": round(q * r, 2)})
    sub = round(sum(l["amt"] for l in lines), 2)
    rate = spec["gst_rate"]
    if spec["tax"] == "intra":
        half = round(sub * rate / 200, 2)
        taxes = [(f"CGST @ {rate/2:g}%", half), (f"SGST @ {rate/2:g}%", half)]
    else:
        taxes = [(f"IGST @ {rate:g}%", round(sub * rate / 100, 2))]
    total = round(sub + sum(t[1] for t in taxes), 2)
    return lines, sub, taxes, total


def vendor_bank(spec):
    v = VENDORS[spec["vendor_id"]]
    return spec.get("bank") or v["bank"]


# ---------- layout: classic (Apex, BrightLine) ----------
def layout_classic(c, spec):
    v = VENDORS[spec["vendor_id"]]
    lines, sub, taxes, total = compute(spec)
    accent = colors.HexColor(spec.get("accent", "#1d3b6e"))
    c.setFillColor(accent)
    c.rect(0, H - 8 * mm, W, 8 * mm, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(18 * mm, H - 24 * mm, v["name"])
    c.setFont("Helvetica", 8.5)
    addr = spec.get("vendor_address", "Plot 22, KIADB Industrial Area, Bengaluru 562114, Karnataka")
    c.drawString(18 * mm, H - 30 * mm, addr)
    c.drawString(18 * mm, H - 35 * mm, f"GSTIN: {v['gstin']}    Phone: {v['phone']}    Email: {v['email']}")
    c.setFont("Helvetica-Bold", 18)
    c.setFillColor(accent)
    c.drawRightString(W - 18 * mm, H - 24 * mm, "TAX INVOICE")
    c.setFillColor(colors.black)

    y = H - 50 * mm
    c.setFont("Helvetica-Bold", 9)
    c.drawString(18 * mm, y, "Bill To")
    c.setFont("Helvetica", 9)
    c.drawString(18 * mm, y - 5 * mm, COMPANY["name"])
    c.drawString(18 * mm, y - 10 * mm, "No. 14, 3rd Cross, Peenya Industrial Area")
    c.drawString(18 * mm, y - 15 * mm, "Bengaluru 560058, Karnataka")
    c.drawString(18 * mm, y - 20 * mm, f"GSTIN: {COMPANY['gstin']}")

    meta = []
    if spec.get("invoice_number"):
        meta.append(("Invoice No.", spec["invoice_number"]))
    if spec.get("date"):
        meta.append(("Invoice Date", spec["date_str"]))
    if spec.get("po_ref"):
        meta.append(("PO Ref", spec["po_ref"]))
    if spec.get("due_str"):
        meta.append(("Due Date", spec["due_str"]))
    meta.append(("Place of Supply", "Karnataka (29)"))
    my = y
    for k, val in meta:
        c.setFont("Helvetica-Bold", 9)
        c.drawString(120 * mm, my, k)
        c.setFont("Helvetica", 9)
        c.drawString(150 * mm, my, ": " + val)
        my -= 5 * mm

    # table
    y = H - 82 * mm
    cols = [18, 28, 100, 120, 137, 152, 172]
    heads = ["S.No", "Description of Goods", "HSN", "Qty", "Unit", "Rate", "Amount"]
    c.setFillColor(colors.HexColor("#e8edf5"))
    c.rect(16 * mm, y - 2 * mm, W - 32 * mm, 7 * mm, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 8.5)
    for x, h in zip(cols, heads):
        c.drawString(x * mm, y, h)
    c.setFont("Helvetica", 8.5)
    y -= 8 * mm
    for i, l in enumerate(lines, 1):
        c.drawString(cols[0] * mm, y, str(i))
        c.drawString(cols[1] * mm, y, l["desc"])
        c.drawString(cols[2] * mm, y, l["hsn"])
        c.drawString(cols[3] * mm, y, f"{l['qty']:,}")
        c.drawString(cols[4] * mm, y, l["unit"])
        c.drawRightString(167 * mm, y, inr(l["rate"]))
        c.drawRightString(W - 18 * mm, y, inr(l["amt"]))
        y -= 6.5 * mm
    c.line(16 * mm, y + 2 * mm, W - 16 * mm, y + 2 * mm)
    y -= 4 * mm
    rows = [("Taxable Value", sub)] + taxes
    for k, val in rows:
        c.drawString(130 * mm, y, k)
        c.drawRightString(W - 18 * mm, y, inr(val))
        y -= 5.5 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(130 * mm, y - 1 * mm, "Grand Total (INR)")
    c.drawRightString(W - 18 * mm, y - 1 * mm, inr(total))
    y -= 10 * mm
    c.setFont("Helvetica-Oblique", 8.5)
    c.drawString(18 * mm, y, "Amount in words: " + words(total))

    b = vendor_bank(spec)
    y -= 16 * mm
    c.setFont("Helvetica-Bold", 9)
    c.drawString(18 * mm, y, "Bank Details")
    c.setFont("Helvetica", 8.5)
    c.drawString(18 * mm, y - 5 * mm, f"Account Name: {b['account_name']}")
    c.drawString(18 * mm, y - 10 * mm, f"Bank: {b['bank_name']}    A/c No: {b['account_number']}    IFSC: {b['ifsc']}")
    if spec.get("note"):
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(18 * mm, y - 18 * mm, spec["note"])
    c.setFont("Helvetica", 8)
    c.drawRightString(W - 18 * mm, 30 * mm, f"For {v['name']}")
    c.drawRightString(W - 18 * mm, 20 * mm, "Authorised Signatory")
    c.setFillColor(colors.grey)
    c.drawString(18 * mm, 12 * mm, "This is a computer generated invoice. Subject to Bengaluru jurisdiction.")


# ---------- layout: logistics (Sharma) ----------
def layout_logistics(c, spec):
    v = VENDORS[spec["vendor_id"]]
    lines, sub, taxes, total = compute(spec)
    c.setFont("Times-Bold", 20)
    c.drawCentredString(W / 2, H - 22 * mm, "SHARMA LOGISTICS & FREIGHT LLP")
    c.setFont("Times-Roman", 9)
    c.drawCentredString(W / 2, H - 28 * mm, "Gala 7, Bhiwandi Logistics Park, Thane 421302, Maharashtra  |  " + v["phone"])
    c.drawCentredString(W / 2, H - 33 * mm, f"GSTIN {v['gstin']}  |  PAN {v['gstin'][2:12]}")
    c.setLineWidth(1.2)
    c.line(15 * mm, H - 37 * mm, W - 15 * mm, H - 37 * mm)
    c.setFont("Times-Bold", 12)
    c.drawCentredString(W / 2, H - 44 * mm, "FREIGHT BILL")

    c.setFont("Times-Roman", 10)
    y = H - 56 * mm
    c.drawString(18 * mm, y, f"Bill No: {spec['invoice_number']}")
    c.drawString(18 * mm, y - 6 * mm, f"Bill Date: {spec['date_str']}")
    c.drawString(18 * mm, y - 12 * mm, f"Your Order No.: {spec['po_ref']}")
    c.drawString(110 * mm, y, "Billed to:")
    c.drawString(110 * mm, y - 6 * mm, COMPANY["name"])
    c.drawString(110 * mm, y - 12 * mm, "Peenya Industrial Area, Bengaluru")
    c.drawString(110 * mm, y - 18 * mm, f"GSTIN {COMPANY['gstin']}")

    y = H - 86 * mm
    c.setFont("Times-Bold", 10)
    c.rect(15 * mm, y - 3 * mm, W - 30 * mm, 8 * mm)
    c.drawString(18 * mm, y, "Particulars")
    c.drawString(110 * mm, y, "SAC")
    c.drawString(128 * mm, y, "Trips")
    c.drawString(145 * mm, y, "Rate/Trip")
    c.drawRightString(W - 18 * mm, y, "Amount (Rs.)")
    c.setFont("Times-Roman", 10)
    y -= 10 * mm
    for l in lines:
        c.drawString(18 * mm, y, l["desc"])
        c.drawString(110 * mm, y, l["hsn"])
        c.drawString(130 * mm, y, str(l["qty"]))
        c.drawString(145 * mm, y, inr(l["rate"]))
        c.drawRightString(W - 18 * mm, y, inr(l["amt"]))
        y -= 7 * mm
    if spec.get("detail"):
        c.setFont("Times-Italic", 9)
        c.drawString(18 * mm, y, spec["detail"])
        y -= 7 * mm
    c.line(15 * mm, y, W - 15 * mm, y)
    y -= 7 * mm
    c.setFont("Times-Roman", 10)
    c.drawString(120 * mm, y, "Sub Total")
    c.drawRightString(W - 18 * mm, y, inr(sub))
    for k, val in taxes:
        y -= 6 * mm
        c.drawString(120 * mm, y, k)
        c.drawRightString(W - 18 * mm, y, inr(val))
    y -= 8 * mm
    c.setFont("Times-Bold", 11)
    c.drawString(120 * mm, y, "Amount Payable")
    c.drawRightString(W - 18 * mm, y, inr(total))
    y -= 8 * mm
    c.setFont("Times-Italic", 9)
    c.drawString(18 * mm, y, words(total))
    b = vendor_bank(spec)
    y -= 14 * mm
    c.setFont("Times-Roman", 9.5)
    c.drawString(18 * mm, y, f"Kindly remit to {b['bank_name']}, A/c {b['account_number']}, IFSC {b['ifsc']}")
    c.drawString(18 * mm, y - 5 * mm, "Payment due within 15 days of bill date. Interest @18% p.a. on delayed payments.")
    c.drawRightString(W - 18 * mm, 25 * mm, "for Sharma Logistics & Freight LLP")
    c.drawRightString(W - 18 * mm, 18 * mm, "Partner")


# ---------- layout: saas (Nimbus, QuickServe) ----------
def layout_saas(c, spec):
    v = VENDORS[spec["vendor_id"]]
    lines, sub, taxes, total = compute(spec)
    brand = colors.HexColor(spec.get("accent", "#5b3fd1"))
    c.setFillColor(brand)
    c.circle(22 * mm, H - 22 * mm, 5 * mm, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#222222"))
    c.setFont("Helvetica-Bold", 14)
    c.drawString(30 * mm, H - 24 * mm, v["name"].replace(" Pvt Ltd", ""))
    c.setFont("Helvetica", 8)
    c.setFillColor(colors.HexColor("#666666"))
    c.drawString(30 * mm, H - 29 * mm, f"{v['name']}  ·  GSTIN {v['gstin']}  ·  {v['email']}")
    c.setFillColor(colors.HexColor("#222222"))
    c.setFont("Helvetica", 26)
    c.drawString(18 * mm, H - 52 * mm, "Invoice")

    y = H - 64 * mm
    fields = [("Invoice #", spec["invoice_number"]), ("Issued", spec["date_str"]), ("Due", spec["due_str"]),
              ("Purchase Order", spec.get("po_ref") or "—")]
    x = 18 * mm
    for k, val in fields:
        c.setFont("Helvetica", 7.5)
        c.setFillColor(colors.HexColor("#888888"))
        c.drawString(x, y, k)
        c.setFont("Helvetica-Bold", 9.5)
        c.setFillColor(colors.HexColor("#222222"))
        c.drawString(x, y - 5 * mm, val)
        x += 44 * mm
    y -= 18 * mm
    c.setFont("Helvetica", 7.5)
    c.setFillColor(colors.HexColor("#888888"))
    c.drawString(18 * mm, y, "Billed to")
    c.setFillColor(colors.HexColor("#222222"))
    c.setFont("Helvetica", 9)
    c.drawString(18 * mm, y - 5 * mm, f"{COMPANY['name']}  ·  GSTIN {COMPANY['gstin']}")

    y -= 18 * mm
    c.setFont("Helvetica", 7.5)
    c.setFillColor(colors.HexColor("#888888"))
    c.drawString(18 * mm, y, "Description")
    c.drawRightString(140 * mm, y, "Qty")
    c.drawRightString(165 * mm, y, "Unit price")
    c.drawRightString(W - 18 * mm, y, "Amount")
    c.setStrokeColor(colors.HexColor("#dddddd"))
    c.line(18 * mm, y - 2.5 * mm, W - 18 * mm, y - 2.5 * mm)
    c.setFillColor(colors.HexColor("#222222"))
    c.setFont("Helvetica", 9)
    y -= 9 * mm
    for l in lines:
        c.drawString(18 * mm, y, l["desc"])
        c.setFont("Helvetica", 7)
        c.setFillColor(colors.HexColor("#888888"))
        c.drawString(18 * mm, y - 4 * mm, f"SAC {l['hsn']}")
        c.setFillColor(colors.HexColor("#222222"))
        c.setFont("Helvetica", 9)
        c.drawRightString(140 * mm, y, f"{l['qty']} {l['unit']}")
        c.drawRightString(165 * mm, y, inr(l["rate"]))
        c.drawRightString(W - 18 * mm, y, inr(l["amt"]))
        y -= 11 * mm
    c.line(110 * mm, y + 3 * mm, W - 18 * mm, y + 3 * mm)
    rows = [("Subtotal", sub)] + [(k.replace(" @ ", " "), val) for k, val in taxes]
    for k, val in rows:
        y -= 3 * mm
        c.drawString(115 * mm, y, k)
        c.drawRightString(W - 18 * mm, y, inr(val))
        y -= 3 * mm
    y -= 6 * mm
    c.setFont("Helvetica-Bold", 11)
    c.drawString(115 * mm, y, "Total Due (INR)")
    c.drawRightString(W - 18 * mm, y, inr(total))

    b = vendor_bank(spec)
    y -= 22 * mm
    c.setFillColor(colors.HexColor("#f4f4f8"))
    c.rect(18 * mm, y - 22 * mm, W - 36 * mm, 28 * mm, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#222222"))
    c.setFont("Helvetica-Bold", 9)
    c.drawString(22 * mm, y, "Payment details")
    c.setFont("Helvetica", 8.5)
    c.drawString(22 * mm, y - 6 * mm, f"Beneficiary: {b['account_name']}")
    c.drawString(22 * mm, y - 11 * mm, f"Bank: {b['bank_name']}   Account: {b['account_number']}   IFSC: {b['ifsc']}")
    if spec.get("note"):
        c.setFillColor(colors.HexColor("#b00020"))
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(22 * mm, y - 17 * mm, spec["note"])
        c.setFillColor(colors.HexColor("#222222"))
    c.setFont("Helvetica", 7.5)
    c.setFillColor(colors.HexColor("#888888"))
    c.drawString(18 * mm, 14 * mm, "Questions about this invoice? Write to " + v["email"])


# ---------- layout: trader (GreenLeaf) — rendered then 'scanned' ----------
def layout_trader(c, spec):
    v = VENDORS[spec["vendor_id"]]
    lines, sub, taxes, total = compute(spec)
    c.setFont("Courier-Bold", 16)
    c.drawCentredString(W / 2, H - 22 * mm, "GREENLEAF AGRO TRADERS")
    c.setFont("Courier", 9)
    c.drawCentredString(W / 2, H - 28 * mm, "14/2 Market Road, Erode 638001, Tamil Nadu  Ph: " + v["phone"])
    c.drawCentredString(W / 2, H - 33 * mm, "GSTIN: " + v["gstin"])
    c.setFont("Courier-Bold", 12)
    c.drawCentredString(W / 2, H - 42 * mm, "INVOICE")
    c.setFont("Courier", 10)
    y = H - 54 * mm
    c.drawString(18 * mm, y, f"Inv. No: {spec['invoice_number']}")
    c.drawString(120 * mm, y, f"Date: {spec['date_str']}")
    c.drawString(18 * mm, y - 6 * mm, "To: " + COMPANY["name"] + ", Bengaluru")
    c.drawString(18 * mm, y - 12 * mm, "Buyer GSTIN: " + COMPANY["gstin"])
    c.drawString(18 * mm, y - 18 * mm, "Transport: Lorry KA-01-AB-4421   Delivered: Peenya")
    y = H - 84 * mm
    c.setFont("Courier-Bold", 10)
    c.drawString(18 * mm, y, "Item")
    c.drawString(105 * mm, y, "Qty(kg)")
    c.drawString(130 * mm, y, "Rate")
    c.drawRightString(W - 18 * mm, y, "Amount")
    c.line(18 * mm, y - 2 * mm, W - 18 * mm, y - 2 * mm)
    c.setFont("Courier", 10)
    y -= 8 * mm
    for l in lines:
        c.drawString(18 * mm, y, l["desc"])
        c.drawString(108 * mm, y, str(l["qty"]))
        c.drawString(130 * mm, y, inr(l["rate"]))
        c.drawRightString(W - 18 * mm, y, inr(l["amt"]))
        y -= 7 * mm
    c.line(18 * mm, y + 2 * mm, W - 18 * mm, y + 2 * mm)
    y -= 5 * mm
    c.drawString(110 * mm, y, "Total")
    c.drawRightString(W - 18 * mm, y, inr(sub))
    for k, val in taxes:
        y -= 6 * mm
        c.drawString(110 * mm, y, k.replace(" @ ", " "))
        c.drawRightString(W - 18 * mm, y, inr(val))
    y -= 8 * mm
    c.setFont("Courier-Bold", 11)
    c.drawString(110 * mm, y, "Net Amount")
    c.drawRightString(W - 18 * mm, y, inr(total))
    y -= 10 * mm
    c.setFont("Courier", 9)
    c.drawString(18 * mm, y, words(total))
    b = vendor_bank(spec)
    y -= 12 * mm
    c.drawString(18 * mm, y, f"Bank: {b['bank_name']} A/c {b['account_number']} IFSC {b['ifsc']}")
    c.drawString(18 * mm, y - 6 * mm, "Goods once sold will not be taken back.")
    c.setFont("Courier-Oblique", 10)
    c.drawRightString(W - 18 * mm, 30 * mm, "for GreenLeaf Agro Traders")
    c.drawRightString(W - 18 * mm, 22 * mm, "Proprietor")


LAYOUTS = {"classic": layout_classic, "logistics": layout_logistics, "saas": layout_saas, "trader": layout_trader}


def render(spec, path: Path):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(spec.get("invoice_number") or "Invoice")
    LAYOUTS[spec["layout"]](c, spec)
    c.showPage()
    c.save()
    data = buf.getvalue()
    if spec.get("scanned"):
        data = scanify(data, seed=spec.get("seed", 7))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print("wrote", path.relative_to(ROOT), "(scanned)" if spec.get("scanned") else "")


def scanify(pdf_bytes: bytes, seed=7) -> bytes:
    """Rasterise, rotate slightly, add noise and blur — an image-only PDF like a phone/office scan."""
    rnd = random.Random(seed)
    doc = pdfium.PdfDocument(pdf_bytes)
    img = doc[0].render(scale=200 / 72).to_pil().convert("L")
    img = img.rotate(rnd.uniform(-1.2, 1.2), expand=False, fillcolor=245, resample=Image.BICUBIC)
    img = ImageEnhance.Contrast(img).enhance(0.85)
    px = img.load()
    for _ in range(25000):
        x, y = rnd.randrange(img.width), rnd.randrange(img.height)
        px[x, y] = max(0, min(255, px[x, y] + rnd.randint(-70, 40)))
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    # warm paper tint
    img = Image.merge("RGB", (img.point(lambda p: min(255, p + 4)), img, img.point(lambda p: max(0, p - 8))))
    out = io.BytesIO()
    img.save(out, format="PDF", resolution=200)
    return out.getvalue()


def d(s):  # '2026-11-24' -> '24-11-2026' / various formats per vendor
    y, m, dd = s.split("-")
    return f"{dd}-{m}-{y}"


MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def d_long(s):
    y, m, dd = s.split("-")
    return f"{int(dd)} {MONTHS[int(m)-1]} {y}"


def d_slash(s):
    y, m, dd = s.split("-")
    return f"{dd}/{m}/{y}"


BOX = ("Corrugated shipper box 5-ply 18x12x10 in", "4819", None, "pcs", 18.00)

SPECS = [
    # ----------------- DEMO: happy path + edge cases -----------------
    dict(folder="demo", file="01_happy_path_apex_packaging.pdf", layout="classic", vendor_id="V001",
         invoice_number="APX/2026/1187", date="2026-11-24", date_str=d("2026-11-24"), due_str=d("2026-12-24"),
         po_ref="PO-4501", tax="intra", gst_rate=18,
         lines=[("Corrugated shipper box 5-ply 18x12x10 in", "4819", 10000, "pcs", 18.00),
                ("Printed carton labels 100x150 mm", "4821", 20000, "pcs", 0.75)]),
    dict(folder="demo", file="02_edge_scanned_no_po_greenleaf.pdf", layout="trader", vendor_id="V005", scanned=True, seed=11,
         invoice_number="GLA/1123", date="2026-11-21", date_str=d_slash("2026-11-21"), po_ref=None,
         tax="inter", gst_rate=5,
         lines=[("Turmeric finger, Salem grade", "0910", 500, "kg", 160.00),
                ("Dried red chilli, Guntur S4", "0904", 300, "kg", 220.00)]),
    dict(folder="demo", file="03_edge_split_billing_over_po_sharma.pdf", layout="logistics", vendor_id="V002",
         invoice_number="SLF/26-27/0146", date="2026-11-25", date_str=d_long("2026-11-25"),
         po_ref="PO-4502", tax="inter", gst_rate=18,
         detail="November 2026 movements: 20 trips Bengaluru to Bhiwandi (LR nos. 8811-8830)",
         lines=[("Line-haul freight Bengaluru-Mumbai (per trip)", "996511", 20, "trip", 12500.00)]),
    dict(folder="demo", file="04_edge_disguised_duplicate_brightline.pdf", layout="classic", vendor_id="V003", accent="#0f6b4f",
         vendor_address="41, 2nd Main, Rajajinagar Industrial Town, Bengaluru 560044, Karnataka",
         invoice_number="INV/26/42", date="2026-11-19", date_str=d("2026-11-19"), due_str=d("2026-12-19"),
         po_ref="PO 4503", tax="intra", gst_rate=18,
         lines=[("A4 copier paper 75 gsm (ream)", "4802", 100, "ream", 260.00),
                ("Whiteboard markers (box of 10)", "9608", 50, "box", 180.00),
                ("Box file, lever arch", "4820", 100, "pcs", 75.00)]),
    dict(folder="demo", file="05_edge_bank_details_changed_nimbus.pdf", layout="saas", vendor_id="V004",
         invoice_number="NCS/2026/1109", date="2026-11-26", date_str=d_long("2026-11-26"), due_str=d_long("2026-12-11"),
         po_ref="PO-4505", tax="intra", gst_rate=18,
         bank={"bank_name": "Yes Bank", "account_number": "038845100002761", "ifsc": "YESB0000388",
               "account_name": "Nimbus Cloud Services"},
         note="Please note: we have moved our banking to Yes Bank this month. Kindly update your records.",
         lines=[("Managed cloud hosting & database - Nov 2026", "998315", 1, "month", 120000.00)]),
    dict(folder="demo", file="06_bonus_missing_invoice_number_apex.pdf", layout="classic", vendor_id="V001",
         invoice_number=None, date=None, date_str=None, due_str=None,
         po_ref="PO-4506", tax="intra", gst_rate=18,
         lines=[("Stretch wrap film 23 micron, 500 mm roll", "3920", 200, "roll", 450.00)]),

    # ----------------- SEED: history processed at startup -----------------
    dict(folder="seed", file="s01_apex_1102.pdf", processed_at="2026-10-09T11:20:00", layout="classic", vendor_id="V001",
         invoice_number="APX/2026/1102", date="2026-10-07", date_str=d("2026-10-07"), due_str=d("2026-11-06"),
         po_ref="PO-4470", tax="intra", gst_rate=18,
         lines=[("Corrugated shipper box 5-ply 18x12x10 in", "4819", 8000, "pcs", 18.00)]),
    dict(folder="seed", file="s02_nimbus_1004.pdf", processed_at="2026-10-28T15:05:00", layout="saas", vendor_id="V004",
         invoice_number="NCS/2026/1004", date="2026-10-27", date_str=d_long("2026-10-27"), due_str=d_long("2026-11-11"),
         po_ref="PO-4485", tax="intra", gst_rate=18,
         lines=[("Managed cloud hosting & database - Oct 2026", "998315", 1, "month", 120000.00)]),
    dict(folder="seed", file="s03_brightline_0031.pdf", processed_at="2026-10-14T10:02:00", layout="classic", vendor_id="V003", accent="#0f6b4f",
         vendor_address="41, 2nd Main, Rajajinagar Industrial Town, Bengaluru 560044, Karnataka",
         invoice_number="INV-2026-0031", date="2026-10-11", date_str=d("2026-10-11"), due_str=d("2026-11-10"),
         po_ref="PO-4480", tax="intra", gst_rate=18,
         lines=[("Toner cartridge HP 107A compatible", "8443", 20, "pcs", 3200.00)]),
    dict(folder="seed", file="s04_quickserve_0915.pdf", processed_at="2026-10-17T12:40:00", layout="saas", vendor_id="V006", accent="#c2410c",
         invoice_number="QS/26/0915", date="2026-10-15", date_str=d_long("2026-10-15"), due_str=d_long("2026-11-14"),
         po_ref="PO-4490", tax="intra", gst_rate=18,
         lines=[("Housekeeping & facility upkeep - Sept 2026", "998533", 1, "month", 85000.00)]),
    dict(folder="seed", file="s05_brightline_0038.pdf", processed_at="2026-10-22T16:18:00", layout="classic", vendor_id="V003", accent="#0f6b4f",
         vendor_address="41, 2nd Main, Rajajinagar Industrial Town, Bengaluru 560044, Karnataka",
         invoice_number="INV-2026-0038", date="2026-10-21", date_str=d("2026-10-21"), due_str=d("2026-11-20"),
         po_ref="PO-4492", tax="intra", gst_rate=18,
         lines=[("Ergonomic mesh office chair", "9401", 10, "pcs", 9100.00)]),
    dict(folder="seed", file="s06_brightline_0042.pdf", processed_at="2026-10-30T09:47:00", layout="classic", vendor_id="V003", accent="#0f6b4f",
         vendor_address="41, 2nd Main, Rajajinagar Industrial Town, Bengaluru 560044, Karnataka",
         invoice_number="INV-2026-0042", date="2026-10-28", date_str=d("2026-10-28"), due_str=d("2026-11-27"),
         po_ref="PO-4503", tax="intra", gst_rate=18,
         lines=[("A4 copier paper 75 gsm (ream)", "4802", 100, "ream", 260.00),
                ("Whiteboard markers (box of 10)", "9608", 50, "box", 180.00),
                ("Box file, lever arch", "4820", 100, "pcs", 75.00)]),
    dict(folder="seed", file="s07_sharma_0118.pdf", processed_at="2026-11-03T14:30:00", layout="logistics", vendor_id="V002",
         invoice_number="SLF/26-27/0118", date="2026-10-31", date_str=d_long("2026-10-31"),
         po_ref="PO-4502", tax="inter", gst_rate=18,
         detail="October 2026 movements: 24 trips Bengaluru to Bhiwandi (LR nos. 8701-8724)",
         lines=[("Line-haul freight Bengaluru-Mumbai (per trip)", "996511", 24, "trip", 12500.00)]),
]


def main():
    manifest = {"demo": [], "seed": []}
    for spec in SPECS:
        render(spec, ROOT / "samples" / spec["folder"] / spec["file"])
        if spec["folder"] == "seed":
            manifest["seed"].append({"file": spec["file"], "processed_at": spec["processed_at"]})
    (ROOT / "samples" / "seed" / "manifest.json").write_text(json.dumps(manifest["seed"], indent=2))


if __name__ == "__main__":
    main()
