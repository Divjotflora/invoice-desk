"""Outbound communication drafts. Templated, not generated: what we ask a vendor
for must be exact, and contact details always come from the vendor master —
never from the invoice (a fraudulent invoice would carry the fraudster's email)."""
from .master import COMPANY
from .normalize import inr, mask_account


def vendor_email(vendor, ex, findings):
    asks = []
    codes = {f["code"] for f in findings}
    if "missing_invoice_number" in codes:
        asks.append("an invoice number")
    if "missing_invoice_date" in codes:
        asks.append("the invoice date")
    if "missing_total" in codes:
        asks.append("a clearly stated total amount payable")
    if "wrong_tax_type" in codes:
        f = next(f for f in findings if f["code"] == "wrong_tax_type")
        asks.append(f"tax charged as {f['data']['expected']} instead of {f['data']['found']} (supply from "
                    f"{f['data']['vendor_state']} to Karnataka)")
    if "buyer_gstin_mismatch" in codes or "buyer_gstin_missing" in codes:
        asks.append(f"our GSTIN {COMPANY['gstin']} on the invoice so we can claim input tax credit")
    if "arithmetic_mismatch" in codes or "tax_math_mismatch" in codes:
        asks.append("corrected totals — the line items, tax and total on the copy we received do not add up")
    if "po_not_found" in codes or "po_low_confidence" in codes:
        asks.append("the purchase order number this invoice relates to")

    ref = ex.get("invoice_number") or "your recent invoice"
    amt = inr(ex.get("total")) if ex.get("total") else "the amount shown"
    lines = [f"Dear {vendor['contact']},", ""]
    bank_change = "bank_changed" in codes
    if asks:
        lines += [f"Thank you for {('invoice ' + ref) if ex.get('invoice_number') else 'your invoice'} for {amt}"
                  f"{(' against our purchase order ' + ex['po_number']) if ex.get('po_number') else ''}. "
                  f"Before we can schedule payment, we need a corrected copy that includes:", ""]
        lines += [f"  • {a[0].upper() + a[1:]}" for a in asks]
        lines += [""]
    if bank_change:
        b = (ex.get("bank") or {})
        if not asks:
            lines += [f"Thank you for invoice {ref} for {amt}.", ""]
        lines += [f"The invoice asks us to pay into a {b.get('bank_name') or 'different'} account ending "
                  f"{(b.get('account_number') or '????')[-4:]}, which differs from the account we hold for you. "
                  f"For your protection we don't change bank details based on an invoice or email.",
                  "",
                  "To update them, please send a signed bank-change request on your letterhead along with a "
                  "cancelled cheque or bank confirmation letter. We will also call you on the number we have on "
                  "file to confirm before any payment is released.", ""]
    lines += ["Payment will be processed as soon as this is resolved.", "",
              "Regards,", "Accounts Payable", COMPANY["name"], COMPANY["ap_email"]]
    ident = f"invoice {ex['invoice_number']}" if ex.get("invoice_number") else \
        f"your invoice for {amt}" + (f" ({ex['po_number']})" if ex.get("po_number") else "")
    subject = (f"Bank details verification needed — {ident}" if bank_change and not asks else
               f"Corrected invoice needed — {ident}")
    return {"to": vendor["email"], "to_name": vendor["contact"], "subject": subject, "body": "\n".join(lines),
            "note": "Sent to the address on the vendor master, not the one printed on the invoice."}
