import asyncio
import json
import os
import threading
import uuid
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import db, extract_llm, pipeline, reader
from .master import COMPANY, POS, RULES, VENDORS, VENDOR_BY_ID, po_value
from .normalize import mask_account

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "samples"
STORAGE = Path(os.environ.get("AP_STORAGE", Path(__file__).resolve().parents[1] / "storage"))
STORAGE.mkdir(parents=True, exist_ok=True)
FRONTEND = ROOT / "frontend" / "dist"

SAMPLE_INFO = {
    "01_happy_path_apex_packaging.pdf": ("Happy path", "Clean digital invoice that matches its PO exactly", "Apex Packaging"),
    "02_edge_scanned_no_po_greenleaf.pdf": ("Edge case", "Scanned paper invoice with no PO number on it", "GreenLeaf Agro Traders"),
    "03_edge_split_billing_over_po_sharma.pdf": ("Edge case", "Second freight bill that pushes a blanket PO over its value", "Sharma Logistics"),
    "04_edge_disguised_duplicate_brightline.pdf": ("Edge case", "Already-paid invoice re-sent with a reformatted number and new date", "BrightLine Office Supplies"),
    "05_edge_bank_details_changed_nimbus.pdf": ("Edge case", "Vendor asks to be paid into a new bank account", "Nimbus Cloud Services"),
    "06_bonus_missing_invoice_number_apex.pdf": ("Extra", "Invoice with no invoice number or date", "Apex Packaging"),
}

app = FastAPI(title="Invoice Desk — AP automation")


# ----------------------------------------------------------------------------- startup / seed
def seed():
    manifest = json.loads((SAMPLES / "seed" / "manifest.json").read_text())
    for item in manifest:
        data = (SAMPLES / "seed" / item["file"]).read_bytes()
        run_id = uuid.uuid4().hex[:12]
        (STORAGE / f"{run_id}.pdf").write_bytes(data)
        ts = item["processed_at"]
        pipeline.process(run_id, data, item["file"].split("_", 1)[1].replace("_", " ").replace(".pdf", "").title() + ".pdf",
                         source="history", engine="rules", delay=0, today=date.fromisoformat(ts[:10]), ts=ts)


@app.on_event("startup")
def startup():
    db.conn()
    db.execute("UPDATE runs SET status='error', headline='Interrupted by a restart' WHERE status='running'")
    if not db.query("SELECT id FROM runs LIMIT 1"):
        seed()


# ----------------------------------------------------------------------------- runs
def _start(data: bytes, filename: str, source: str, engine: str):
    if filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
        data = reader.image_to_pdf(data)
    elif not data[:5] == b"%PDF-":
        raise HTTPException(400, "Upload a PDF, or a photo of an invoice (PNG/JPG).")
    run_id = uuid.uuid4().hex[:12]
    (STORAGE / f"{run_id}.pdf").write_bytes(data)
    threading.Thread(target=pipeline.process, args=(run_id, data, filename, source, engine), daemon=True).start()
    return {"id": run_id}


@app.post("/api/runs")
async def create_run(file: UploadFile | None = File(None), sample: str | None = Form(None), engine: str = Form("auto")):
    if sample:
        path = SAMPLES / "demo" / Path(sample).name
        if not path.exists():
            raise HTTPException(404, "Unknown sample")
        return _start(path.read_bytes(), path.name, "sample", engine)
    if not file:
        raise HTTPException(400, "Attach an invoice file or choose a sample.")
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "File is larger than 15 MB.")
    return _start(data, file.filename or "upload.pdf", "upload", engine)


def _row(r):
    r = dict(r)
    r["categories"] = json.loads(r["categories"]) if r.get("categories") else []
    r.pop("result", None)
    return r


@app.get("/api/runs")
def list_runs(limit: int = 200):
    rows = db.query("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,))
    return [_row(r) for r in rows]


def _events(run_id, after=0):
    out = []
    for e in db.query("SELECT * FROM events WHERE run_id=? AND id>? ORDER BY id", (run_id, after)):
        e["payload"] = json.loads(e["payload"] or "{}")
        out.append(e)
    return out


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    rows = db.query("SELECT * FROM runs WHERE id=?", (run_id,))
    if not rows:
        raise HTTPException(404, "Run not found")
    r = rows[0]
    result = json.loads(r["result"]) if r.get("result") else None
    return {"run": _row(r), "result": result, "events": _events(run_id), "stages": pipeline.STAGES}


@app.get("/api/runs/{run_id}/stream")
async def stream(run_id: str):
    async def gen():
        last = 0
        idle = 0
        while True:
            evs = _events(run_id, last)
            for e in evs:
                last = e["id"]
                yield f"event: stage\ndata: {json.dumps(e, default=str)}\n\n"
            st = db.query("SELECT status FROM runs WHERE id=?", (run_id,))
            if st and st[0]["status"] != "running" and not evs:
                yield f"event: done\ndata: {json.dumps({'status': st[0]['status']})}\n\n"
                return
            idle = 0 if evs else idle + 1
            if idle and idle % 60 == 0:
                yield ": keep-alive\n\n"
            if idle > 3000:
                return
            await asyncio.sleep(0.12)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/runs/{run_id}/document")
def document(run_id: str):
    p = STORAGE / f"{Path(run_id).name}.pdf"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="application/pdf")


@app.get("/api/runs/{run_id}/preview.png")
def preview(run_id: str):
    p = STORAGE / f"{Path(run_id).name}.pdf"
    if not p.exists():
        raise HTTPException(404)
    cache = STORAGE / f"{Path(run_id).name}.png"
    if not cache.exists():
        cache.write_bytes(reader.render_preview(p.read_bytes()))
    return Response(cache.read_bytes(), media_type="image/png", headers={"Cache-Control": "max-age=86400"})


# ----------------------------------------------------------------------------- samples / master / stats
@app.get("/api/samples")
def samples():
    out = []
    for f in sorted((SAMPLES / "demo").glob("*.pdf")):
        kind, desc, vendor = SAMPLE_INFO.get(f.name, ("Sample", f.stem, ""))
        out.append({"file": f.name, "kind": kind, "description": desc, "vendor": vendor})
    return out


@app.get("/api/samples/{name}")
def sample_file(name: str):
    p = SAMPLES / "demo" / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="application/pdf", filename=p.name)


@app.get("/api/master")
def master():
    approved = db.query("""SELECT pc.po_number, SUM(pc.amount) billed FROM po_consumption pc JOIN runs r ON r.id=pc.run_id
                           WHERE r.decision='APPROVE' GROUP BY pc.po_number""")
    billed = {r["po_number"]: r["billed"] for r in approved}
    invoices = {}
    for r in db.query("SELECT po_number, invoice_number, decision, id FROM runs WHERE po_number IS NOT NULL AND status='done' ORDER BY created_at"):
        invoices.setdefault(r["po_number"], []).append(r)
    pos = []
    for p in POS:
        v = po_value(p)
        b = billed.get(p["po_number"], 0)
        pos.append({**p, "vendor_name": VENDOR_BY_ID[p["vendor_id"]]["name"], "value": v, "billed": b,
                    "remaining": round(v - b, 2), "invoices": invoices.get(p["po_number"], [])})
    vendors = [{**v, "bank": {**v["bank"], "account_number": mask_account(v["bank"]["account_number"])}} for v in VENDORS]
    return {"company": COMPANY, "vendors": vendors, "pos": pos, "rules": RULES}


@app.get("/api/stats")
def stats():
    rows = db.query("SELECT * FROM runs WHERE status='done'")
    n = len(rows)
    by = {"APPROVE": 0, "HOLD": 0, "REJECT": 0}
    value = {"APPROVE": 0.0, "HOLD": 0.0, "REJECT": 0.0}
    cats = {}
    for r in rows:
        by[r["decision"]] = by.get(r["decision"], 0) + 1
        value[r["decision"]] = value.get(r["decision"], 0) + (r["total"] or 0)
        for c in json.loads(r["categories"] or "[]"):
            cats[c] = cats.get(c, 0) + 1
    live = [r for r in rows if r["source"] != "history"]
    durs = [r["duration_ms"] for r in live if r["duration_ms"]]
    return {
        "total": n, "by_decision": by, "value_by_decision": value,
        "auto_approve_rate": (by["APPROVE"] / n) if n else 0,
        "exceptions": sorted([{"category": k, "count": v} for k, v in cats.items()], key=lambda x: -x["count"]),
        "avg_duration_ms": int(sum(durs) / len(durs)) if durs else None,
        "prevented": sum((r["total"] or 0) for r in rows if r["decision"] == "REJECT"),
        "held_value": value["HOLD"],
    }


@app.get("/api/health")
def health():
    return {"ok": True, "llm_configured": extract_llm.available(),
            "engine": "Gemini" if extract_llm.available() else "Offline rule-based extractor",
            "models": extract_llm.model_list(), "time": datetime.now().isoformat(timespec="seconds")}


@app.post("/api/engine/test")
def engine_test():
    return extract_llm.ping()


@app.post("/api/reset")
def reset():
    db.reset()
    for f in STORAGE.glob("*"):
        f.unlink()
    seed()
    return {"ok": True}


# ----------------------------------------------------------------------------- frontend
if FRONTEND.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = FRONTEND / path
        if path and f.is_file():
            return FileResponse(f)
        return FileResponse(FRONTEND / "index.html")
else:
    @app.get("/")
    def root():
        return JSONResponse({"message": "API running. Build the frontend (frontend/dist) to get the UI."})
