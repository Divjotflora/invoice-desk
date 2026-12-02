import json
import os
import sqlite3
import threading
from pathlib import Path

DB_PATH = Path(os.environ.get("AP_DB_PATH", Path(__file__).resolve().parents[1] / "ap.db"))
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  finished_at TEXT,
  filename TEXT,
  file_hash TEXT,
  source TEXT,              -- upload | sample | seed
  status TEXT NOT NULL,     -- running | done | error
  decision TEXT,            -- APPROVE | HOLD | REJECT
  headline TEXT,
  vendor_id TEXT,
  vendor_name TEXT,
  invoice_number TEXT,
  invoice_date TEXT,
  po_number TEXT,
  total REAL,
  approvable_amount REAL,
  engine TEXT,
  duration_ms INTEGER,
  confidence REAL,
  categories TEXT,          -- json list of exception categories
  result TEXT               -- full json result
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  stage TEXT NOT NULL,
  status TEXT NOT NULL,     -- running | pass | warn | fail | info
  title TEXT,
  payload TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_run ON events(run_id, id);
CREATE TABLE IF NOT EXISTS ledger (
  run_id TEXT PRIMARY KEY,
  vendor_id TEXT,
  invoice_number TEXT,
  norm_number TEXT,
  core_number TEXT,
  invoice_date TEXT,
  po_number TEXT,
  subtotal REAL,
  total REAL,
  decision TEXT,
  line_sig TEXT,
  file_hash TEXT
);
CREATE TABLE IF NOT EXISTS po_consumption (
  run_id TEXT,
  po_number TEXT,
  line_idx INTEGER,
  quantity REAL,
  amount REAL
);
"""


def connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


_conn = None


def conn():
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = connect()
        _conn.executescript(SCHEMA)
    return _conn


def execute(sql, params=()):
    with _lock:
        c = conn()
        cur = c.execute(sql, params)
        c.commit()
        return cur


def query(sql, params=()):
    with _lock:
        return [dict(r) for r in conn().execute(sql, params).fetchall()]


def reset():
    with _lock:
        c = conn()
        for t in ("runs", "events", "ledger", "po_consumption"):
            c.execute(f"DELETE FROM {t}")
        c.commit()


def dumps(o):
    return json.dumps(o, ensure_ascii=False, default=str)
