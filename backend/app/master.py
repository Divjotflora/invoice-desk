import json
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"


def _load(name):
    return json.loads((DATA / name).read_text())


COMPANY = _load("company.json")
VENDORS = _load("vendors.json")
POS = _load("purchase_orders.json")
RULES = _load("rules.json")

VENDOR_BY_ID = {v["id"]: v for v in VENDORS}
PO_BY_NUMBER = {p["po_number"]: p for p in POS}


def po_value(po):
    return round(sum(l["quantity"] * l["unit_price"] for l in po["lines"]), 2)
