"""Persistent derived invoice index. OneDrive remains authoritative."""
import hashlib
import json
import sqlite3
import time

SCHEMA = 1

def version_key(owner, root, item, project):
    # Use eTag rather than timestamps alone; if absent, bypass the index.
    ident, etag = item.get("id"), item.get("eTag")
    if not ident or not etag:
        return None
    raw = json.dumps([SCHEMA, owner, root, ident, etag, item.get("name"), project],
                     ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

class InvoiceIndex:
    def __init__(self, path):
        self.path = path

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.execute("CREATE TABLE IF NOT EXISTS invoice_pdf_index "
                   "(key TEXT PRIMARY KEY, subtotal REAL, checked REAL NOT NULL)")
        return db

    def get(self, key):
        if key is None:
            return False, None
        db = self._connect()
        try:
            row = db.execute("SELECT subtotal FROM invoice_pdf_index WHERE key=?", (key,)).fetchone()
            return (True, row[0]) if row is not None else (False, None)
        finally:
            db.close()

    def put(self, key, subtotal):
        if key is None:
            return
        db = self._connect()
        try:
            with db:
                db.execute("INSERT OR REPLACE INTO invoice_pdf_index VALUES (?, ?, ?)",
                           (key, subtotal, time.time()))
                db.execute("DELETE FROM invoice_pdf_index WHERE checked < ?", (time.time()-180*86400,))
        finally:
            db.close()
