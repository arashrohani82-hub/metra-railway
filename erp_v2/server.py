import os
import base64
import binascii
import secrets
import hashlib
import hmac
import time
from urllib.parse import parse_qs
from pathlib import Path
import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import Response, HTMLResponse, RedirectResponse
import uvicorn
if os.environ.get("ERP_MODE") != "sandbox":
    raise RuntimeError("Sandbox mode required")
url = os.environ["DATABASE_URL"]
if ".railway.internal" not in url:
    raise RuntimeError("Private database required")
with psycopg.connect(url, autocommit=True) as conn:
    for path in sorted(Path(__file__).parent.joinpath("migrations").glob("*.sql")):
        conn.execute(path.read_text())
    from selftest import run
    run(conn)
    if os.environ.get('ERP_CONTROL_SNAPSHOT'):
        from import_snapshot import import_snapshot
        count = import_snapshot(conn, os.environ['ERP_CONTROL_SNAPSHOT'], 'onedrive-control-project')
        print(f'ERP snapshot imported: {count} rows', flush=True)
    if os.environ.get("ERP_RECEIPT_SNAPSHOT"):
        import json
        records=json.loads(os.environ["ERP_RECEIPT_SNAPSHOT"])
        with conn.transaction():
            conn.execute("DELETE FROM erp.receipt_snapshots")
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO erp.receipt_snapshots VALUES (%s,%s,%s,%s,%s,%s,%s)",records)
        print(f"ERP receipt snapshot imported: {len(records)} rows",flush=True)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
preview_user = os.environ["ERP_PREVIEW_USER"]
preview_password = os.environ["ERP_PREVIEW_PASSWORD"]
if not preview_user or len(preview_password) < 24:
    raise RuntimeError("Preview credentials must be configured before exposing this service")

def login_page(error=False):
    warning = '<p role="alert" class="error">Mot de passe incorrect. Réessayez.</p>' if error else ''
    return HTMLResponse('''<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Connexion · Metra ERP V2</title><style>
    body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f4f7fb;color:#1c304b;font:16px system-ui,sans-serif;padding:20px}main{width:min(100%,420px);background:#fff;padding:30px;border-radius:16px;box-shadow:0 12px 35px #1d3c5a22}h1{font-size:1.5rem;margin:0 0 9px}p{color:#61708a;line-height:1.5}label{display:block;font-weight:600;margin:24px 0 8px}input,button{box-sizing:border-box;width:100%;font:inherit;padding:13px;border-radius:9px}input{border:1px solid #a9b7ca}button{border:0;background:#1c5fa3;color:white;font-weight:700;margin-top:16px}.error{color:#a12222}
    </style><main><h1>Metra ERP V2</h1><p>Aperçu privé des projets. Entrez le mot de passe qui vous a été transmis.</p>'''+warning+'''<form method="post" action="/login"><label for="password">Mot de passe</label><input id="password" name="password" type="password" autocomplete="current-password" required autofocus><button type="submit">Ouvrir l’aperçu</button></form></main></html>''', headers={"Cache-Control":"no-store","X-Robots-Tag":"noindex, nofollow"})

def session_valid(value):
    try:
        expiration, nonce, signature = value.split(".", 2)
        if int(expiration) <= time.time() or len(nonce) != 24:
            return False
        expected = hmac.new(preview_password.encode(), f"{expiration}.{nonce}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)
    except (ValueError, AttributeError):
        return False

@app.middleware("http")
async def protect_preview(request: Request, call_next):
    # Railway's healthcheck contains no project data and must work without auth.
    if request.url.path not in ("/health", "/login"):
        header = request.headers.get("authorization", "")
        try:
            scheme, encoded = header.split(" ", 1)
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
            authorized = (scheme.lower() == "basic"
                          and secrets.compare_digest(username, preview_user)
                          and secrets.compare_digest(password, preview_password))
        except (ValueError, UnicodeError, binascii.Error):
            authorized = False
        authorized = authorized or session_valid(request.cookies.get("erp_preview", ""))
        if not authorized:
            return login_page() if request.url.path == "/" else Response(status_code=401,
                headers={"Cache-Control": "no-store"})
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response

@app.post("/login")
async def login(request: Request):
    if int(request.headers.get("content-length", "0") or 0) > 1024:
        return Response(status_code=413)
    body = await request.body()
    if len(body) > 1024:
        return Response(status_code=413)
    password = parse_qs(body.decode("utf-8", errors="replace")).get("password", [""])[0]
    if not secrets.compare_digest(password, preview_password):
        return login_page(error=True)
    expiration = str(int(time.time()) + 8 * 3600)
    nonce = secrets.token_hex(12)
    signature = hmac.new(preview_password.encode(), f"{expiration}.{nonce}".encode(), hashlib.sha256).hexdigest()
    response = RedirectResponse("/", status_code=303)
    response.set_cookie("erp_preview", f"{expiration}.{nonce}.{signature}", max_age=8*3600,
                        httponly=True, secure=True, samesite="lax")
    response.headers["Cache-Control"] = "no-store"
    return response
@app.get("/health")
def health():
    with psycopg.connect(url) as conn:
        conn.execute("SELECT 1 FROM erp.projects LIMIT 1")
    return {"status":"ok","mode":"sandbox"}

@app.get("/summary")
def summary():
    with psycopg.connect(url) as conn:
        row=conn.execute("SELECT count(*),count(*) FILTER (WHERE source_rows>1),sum(reported_contract),sum(reported_uncollected_contract) FROM erp.snapshot_reconciliation").fetchone()
        verified=conn.execute("SELECT count(*),sum(balance) FROM erp.invoice_balances WHERE sent_at IS NOT NULL AND balance>0 AND currency='CAD'").fetchone()
    return {"mode":"sandbox","project_count":row[0],"duplicate_codes":row[1],"reported_contract_cad":str(row[2]) if row[2] is not None else None,"reported_uncollected_contract_cad":str(row[3]) if row[3] is not None else None,"verified_open_invoice_count":verified[0],"verified_open_invoice_cad":str(verified[1]) if verified[1] is not None else None}


@app.get("/receipt-summary")
def receipt_summary():
    with psycopg.connect(url) as conn:
        rows=conn.execute("SELECT invoice_number,receipt_count,received,source_invoice_total,source_balance FROM erp.receipt_reconciliation ORDER BY invoice_number").fetchall()
    return {"verified_dispatch":False,"rows":[dict(zip(["invoice","receipts","received","source_total","source_balance"],[str(v) if v is not None else None for v in r])) for r in rows]}
from html import escape
@app.get("/",response_class=HTMLResponse)
def dashboard():
    s=summary()
    with psycopg.connect(url) as conn:
        rows=conn.execute("SELECT project_code,source_rows,reported_contract,reported_uncollected_contract FROM erp.snapshot_reconciliation ORDER BY project_code").fetchall()
    def cell(v): return escape(str(v)) if v is not None else "—"
    body="".join("<tr>"+"".join("<td>"+cell(v)+"</td>" for v in row)+"</tr>" for row in rows)
    return """<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Metra ERP V2 · Aperçu privé</title><style>
    :root{font:16px system-ui,sans-serif;color:#21324b;background:#f5f7fb}*{box-sizing:border-box}body{margin:0}header{background:#152b48;color:white;padding:22px max(24px,calc((100vw - 1100px)/2));display:flex;justify-content:space-between;align-items:center;gap:12px}header strong{font-size:1.3rem}header span{background:#e59b43;color:#182538;padding:7px 11px;border-radius:22px;font-size:.8rem;font-weight:700}main{max-width:1100px;margin:36px auto;padding:0 20px}h1{font-size:1.9rem;margin:0 0 8px}p{line-height:1.5}.muted{color:#62718a}.notice{padding:14px 18px;background:#fff1d9;border-left:4px solid #de922f;border-radius:8px;margin:26px 0}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:14px;margin:28px 0}.card{background:white;border:1px solid #e3e9f1;border-radius:12px;padding:20px}.card b{display:block;font-size:1.5rem;margin-top:8px}.table-wrap{overflow-x:auto;background:white;border:1px solid #e3e9f1;border-radius:12px}table{border-collapse:collapse;width:100%;min-width:680px}th,td{padding:14px;text-align:left;border-bottom:1px solid #edf0f5}th{background:#eaf0f8;font-size:.85rem}tr:last-child td{border-bottom:0}a{color:#145aa3}footer{color:#62718a;margin:24px 0;font-size:.85rem}
    </style><header><strong>Metra Consultation · ERP V2</strong><span>APERÇU PRIVÉ</span></header><main><h1>Vue des projets</h1><p class="muted">État du prototype et rapprochement des données importées.</p><div class="notice">Données de démonstration importées depuis un instantané. Les soldes déclarés ne constituent pas des comptes clients vérifiés.</div><section class="cards"><div class="card">Projets importés<b>"""+cell(s["project_count"])+"""</b></div><div class="card">Codes dupliqués<b>"""+cell(s["duplicate_codes"])+"""</b></div><div class="card">Contrats déclarés (CAD)<b>"""+cell(s["reported_contract_cad"])+"""</b></div><div class="card">Solde déclaré (CAD)<b>"""+cell(s["reported_uncollected_contract_cad"])+"""</b></div></section><h2>Liste des projets</h2><div class="table-wrap"><table><thead><tr><th>Projet</th><th>Lignes sources</th><th>Contrat déclaré (CAD)</th><th>Solde déclaré (CAD)</th></tr></thead><tbody>"""+body+"""</tbody></table></div><footer>Prototype en lecture seule. Aucun changement aux dossiers ni aux factures depuis cette page.</footer></main></html>"""

if __name__ == "__main__":
    uvicorn.run(app,host="0.0.0.0",port=int(os.environ.get("PORT","8080")))
