"""Railway application entrypoint.

Loads the ODS/router Flask application and installs ODS patches before any
auxiliary bot startup work. The Telegram webhook is explicitly rebound to the
final STR/CIV/GEO handler so later runtime monkey-patches cannot bypass it.
"""
import os
import threading

from ods_router import app

# Side-effect patches on app.py.
import ods_recovery  # noqa: E402,F401
# Load the established OneDrive invoice selectors before the department router
# captures its fallback handler. Otherwise the Facturation reply button is
# treated as arbitrary client text.
import invoice_control_runtime  # noqa: E402,F401
import payment_receipt_runtime  # noqa: E402,F401
import invoice_followup_runtime  # noqa: E402
import dashboard_runtime  # noqa: E402,F401  # registers /router/company-metrics for CEO dashboard
import ods_runtime as invoice_runtime  # noqa: E402
# Restore the established offer follow-up chain before the department router
# captures its fallback handler. This also adds 📬 Suivi offres to main_menu().
import followup_persistence_runtime  # noqa: E402,F401
import offer_potential_runtime  # noqa: E402,F401
import department_ods_patch as department_patch  # noqa: E402
import department_contract_templates  # noqa: E402,F401
import justify_pdf_text  # noqa: E402,F401
import department_assumption_questions as department_assumptions  # noqa: E402
import department_storage_fix  # noqa: E402,F401
import email_branding_patch  # noqa: E402,F401

import app as ods_app
import google_review_runtime  # noqa: E402
invoice_followup_runtime.install_menu()
google_review_runtime.install_menu()
import project_capacity_runtime  # noqa: E402
import marketing_runtime  # noqa: E402
import marketing_contact_runtime  # noqa: E402

_menu_refresh_lock = threading.Lock()
_menu_refreshed_chats = set()


def refresh_reply_keyboard(chat_id):
    """Replace Telegram's cached keyboard once on the next authorized interaction."""
    project_search_runtime.ensure_pinned_search(chat_id)
    with _menu_refresh_lock:
        if chat_id in _menu_refreshed_chats:
            return
        if ods_app.tg(chat_id, '📋 Menu mis à jour.', reply_markup=ods_app.main_menu()):
            _menu_refreshed_chats.add(chat_id)


def _answer_callback(callback):
    callback_id = (callback or {}).get('id')
    if not callback_id:
        return
    try:
        ods_app.req.post(
            f'https://api.telegram.org/bot{ods_app.BOT_TOKEN}/answerCallbackQuery',
            json={'callback_query_id': callback_id},
            timeout=10,
        )
    except Exception:
        pass


def department_dispatch(update):
    """Protect CIV/GEO flows from falling back to legacy structural questions."""
    callback = (update or {}).get('callback_query') or {}
    cdata = str(callback.get('data') or '')
    message = callback.get('message') or (update or {}).get('message') or {}
    chat_id = (message.get('chat') or {}).get('id')
    user = callback.get('from') or (update or {}).get('message', {}).get('from') or {}
    uid = str(user.get('id') or chat_id or '')
    data = ods_app.user_data.get(uid, {}) if uid else {}
    if not callback and str(message.get('text') or '').strip() == '/menu':
        if user.get('id') not in ods_app.ALLOWED_USERS:
            ods_app.tg(chat_id, '⛔ Ce bot est privé.')
            return
        # Bypass older handlers that can consume /menu as free-form ODS text.
        ods_app.tg(chat_id, '👋 Metra Consultation\n\nChoisissez une opération :',
                   reply_markup=ods_app.main_menu())
        return
    if project_capacity_runtime.handle(update or {}):
        return
    if google_review_runtime.handle(update or {}):
        return
    if invoice_followup_runtime.handle(update or {}):
        return
    if payment_receipt_runtime.handle_update(update or {}):
        return
    if invoice_control_runtime.handle_billing_address(update or {}):
        return
    code = department_patch._dept(data, uid) if uid else 'STR'

    incoming_text = str(((update or {}).get('message') or {}).get('text') or '')
    if incoming_text in ('🧾 Facturation', '🧾 Facturer un projet') or cdata.startswith('od_invoice_project:'):
        if user.get('id') not in ods_app.ALLOWED_USERS:
            ods_app.tg(chat_id, '⛔ Ce bot est privé.')
            return
        if cdata.startswith('od_invoice_project:'):
            _answer_callback(callback)
            return invoice_runtime.select_onedrive_project(chat_id, uid, cdata.split(':', 1)[1])
        return invoice_runtime.show_onedrive_projects_for_invoice(chat_id, uid)

    if code in ('CIV', 'GEO') and callback:
        if cdata == 'note_none':
            data['special_note'] = ''
            data['special_note_confirmed'] = True
            data.pop('waiting_field', None)
            ods_app.user_data[uid] = data
            ods_app.save_user_data()
            _answer_callback(callback)
            return department_assumptions.ask_next_missing(chat_id, uid)

        if cdata in ('assumption_access_yes', 'assumption_access_no',
                     'assumption_architect_yes', 'assumption_architect_no'):
            # Old structural buttons may still be visible in an in-progress chat.
            # Ignore their value and jump immediately to the correct department flow.
            data['assumption_access'] = False
            data['assumption_access_confirmed'] = True
            data['assumption_architect'] = False
            data['assumption_architect_confirmed'] = True
            ods_app.user_data[uid] = data
            ods_app.save_user_data()
            _answer_callback(callback)
            return department_assumptions.ask_next_missing(chat_id, uid)

    # If a custom special note is being typed in CIV/GEO, finish that common
    # question here and continue directly into discipline-specific confirmations.
    incoming_message = (update or {}).get('message') or {}
    if code in ('CIV', 'GEO') and incoming_message and data.get('waiting_field') == 'special_note':
        text = str(incoming_message.get('text') or '').strip()
        if text:
            data['special_note'] = '' if text.lower() in ('aucune', 'none', 'non') else text
            data['special_note_confirmed'] = True
            data.pop('waiting_field', None)
            ods_app.user_data[uid] = data
            ods_app.save_user_data()
            return department_assumptions.ask_next_missing(chat_id, uid)

    return department_patch.handle_update(update)


# IMPORTANT: app.py's Flask view was registered before the monkey-patch. Rebind
# the registered endpoint itself so /webhook/telegram always dispatches through
# the department-aware handler, rather than relying only on a module global.
def department_webhook():
    if ods_app.WEBHOOK_SECRET:
        supplied = ods_app.request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
        if not ods_app.hmac.compare_digest(supplied, ods_app.WEBHOOK_SECRET):
            return 'forbidden', 403
    data = ods_app.request.get_json(force=True, silent=True)
    if data:
        ods_app.executor.submit(department_dispatch, data)
    return 'ok', 200


app.view_functions['webhook'] = department_webhook
ods_app.logger.warning('RUNTIME CONFIRMED: /webhook/telegram -> DEPARTMENT STR/CIV/GEO HANDLER')
ods_app.logger.warning('RUNTIME CONFIRMED: CIV/GEO assumption guard active before legacy structural prompts')

import household_bot

railway_domain = os.environ.get('RAILWAY_PUBLIC_DOMAIN', '').strip()
if railway_domain:
    household_bot.PUBLIC_URL = f'https://{railway_domain}'

household_bot.init_household_bot(app)
setup_result = household_bot.configure()
household_bot.logger.warning(
    'HOUSEHOLD BOT webhook setup ok=%s url=%s description=%s',
    setup_result.get('ok'),
    f'{household_bot.PUBLIC_URL}/webhook/household' if household_bot.PUBLIC_URL else 'missing',
    (setup_result.get('webhook') or {}).get('description', ''),
)

# Load this last so no later runtime layer can restore the old email signature.
import final_email_branding  # noqa: E402,F401

# Install after all French document/email patches so English output covers the
# actual production templates rather than an earlier, overwritten generator.
import proposal_language  # noqa: E402
proposal_language.install(ods_app, department_patch)
import loi16_runtime  # noqa: E402
loi16_runtime.install(ods_app, department_patch)
import standalone_invoice_runtime
import project_search_runtime
project_search_runtime.start_inline_shortcut()
_french_department_dispatch = department_dispatch


def department_dispatch(update):
    callback = (update or {}).get('callback_query') or {}
    message = callback.get('message') or (update or {}).get('message') or {}
    chat_id = (message.get('chat') or {}).get('id')
    actor = (callback or message).get('from') or {}
    if chat_id and actor.get('id') in ods_app.ALLOWED_USERS:
        refresh_reply_keyboard(chat_id)
    if project_search_runtime.handle(update or {}):
        return
    # Draft storage has its own language and state, independent of ODS intake.
    if marketing_contact_runtime.handle(update or {}):
        return
    if marketing_runtime.handle(update or {}):
        return
    def dispatch_selected(value):
        if standalone_invoice_runtime.handle(value):
            return
        if ods_app.handle_offer_discount(value):
            return
        if loi16_runtime.handle(value):
            return
        return _french_department_dispatch(value)
    return proposal_language.dispatch(update, dispatch_selected, ods_app, department_patch)


def _repair_pending_ods_list():
    # Railway keeps offer history on its persistent volume. This also finds
    # recently sent offers from before this repair was deployed.
    delay = 30
    while True:
        threading.Event().wait(delay)
        try:
            ods_app.reconcile_recent_ods_list()
        except Exception:
            ods_app.logger.exception('Background ODS List reconciliation failed')
        delay = 300


threading.Thread(target=_repair_pending_ods_list, name='ods-list-reconciliation', daemon=True).start()



"""Restricted Telegram library gateway. No changes to proposal workflows."""
import hashlib, hmac, os, re, sqlite3, threading, unicodedata
from urllib.parse import quote
from flask import request, jsonify
import requests

ROOT = 'Metra Structure Inc'
LIB = 'Metra Engineering Library'
CATS = {'STR':'01 - Structural','CIV':'02 - Civil','GEO':'03 - Geotechnical',
        'ARC':'04 - Architecture','ENV':'05 - Envelope','REG':'06 - Regulations',
        'SPEC':'07 - Specifications','REF':'08 - References','ESA':'09 - Environmental'}
lock = threading.Lock()

def norm(s):
    return ''.join(c for c in unicodedata.normalize('NFD',s.casefold()) if not unicodedata.combining(c))


# Each line is a small multilingual engineering vocabulary, not an external API.
TOPICS = {
 'ESA':['environmental site assessment|evaluation environnementale de site|étude environnementale de site|phase i esa|phase 1 esa|phase ii esa|phase 2 esa','contaminated soil|sol contamine|contamination|remediation|decontamination'],
 'GEO':['geotechnique|geotechnical|ژئوتکنیک','forage|borehole|گمانه','capacite portante|bearing capacity|ظرفیت باربری','soil|sols|خاک','rock|roc|سنگ','slope stability|stabilite de talus|پایداری شیب','groundwater|nappe phreatique|آب زیرزمینی'],
 'CIV':['drainage|زهکشی','stormwater|eaux pluviales|آب باران','nivellement|grading|شیب بندی','ruissellement|runoff|رواناب','egout|sewer|فاضلاب','catch basin|puisard|کفشور','swmm'],
 'STR':['structural|structure|سازه','poutre|beam|تیر','steel|acier|فولاد','reinforced concrete|beton arme|بتن مسلح','colonne|column|ستون','mur porteur|load bearing wall|دیوار باربر','retaining wall|mur de soutenement|دیوار حائل','foundation|fondation|فونداسیون','armature|rebar|میلگرد'],
 'ARC':['architecture|architectural|معماری','plan etage|floor plan|پلان طبقه','amenagement interieur|interior design'],
 'ENV':['facade|نما','enveloppe|envelope|پوسته','etancheite|waterproofing|آب بندی','toiture|roofing|بام','mur rideau|curtain wall'],
 'REG':['reglement|regulation|مقررات','code de construction|building code|آیین نامه','municipal bylaw|reglement municipal'],
 'SPEC':['fiche technique|technical data sheet|دیتاشیت','devis technique|specifications|مشخصات فنی','product data|fiche produit']}
def clean(s):
    return ' '.join(re.findall(r'\w+',norm(s).replace('ي','ی').replace('ك','ک')))
def classify_text(text):
    s=' '+clean(text[:180000])+' '
    if re.search(r'\b(phase (i|ii|1|2) esa|environmental site assessment|evaluation environnementale de site|etude environnementale de site|phase (i|ii|1|2) environmental)\b',s[:12000]):
        return 'ESA'
    scores={k:sum(min(6,s.count(' '+clean(w)+' '))*(2 if ' ' in w else 1)
                  for row in rows for w in row.split('|')) for k,rows in TOPICS.items()}
    return max(scores,key=scores.get) if any(scores.values()) else 'REF'

def query_groups(query):
    s=clean(query)
    groups=[]
    for row in sorted((r for rows in TOPICS.values() for r in rows),key=len,reverse=True):
        words=[clean(w) for w in row.split('|')]
        for w in words:
            if ' '+w+' ' in ' '+s+' ':
                groups.append(words)
                s=(' '+s+' ').replace(' '+w+' ',' ').strip()
                break
    return (groups+[[w] for w in s.split()])[:12]

def lookup(con,q):
    groups=query_groups(q)
    if not groups:
        return [[a,b,'',''] for a,b in con.execute('select title,url from docs order by rowid desc limit 8')]
    result={}
    for digest,title,url,kw in con.execute('select digest,title,url,keywords from docs order by rowid desc'):
        meta=clean(kw)
        missing=[g for g in groups if not any(w in meta for w in g)]
        if not missing: result[digest]=[title,url,'','']
        if len(result)>=8: break
        for label,raw,body in con.execute('select label,raw,body from library_pages where digest=? order by rowid',(digest,)):
            if not all(any(w in body for w in g) for g in missing): continue
            match=next((w for g in (missing or groups) for w in g if w in body),None)
            if match:
                off=max(0,body.find(match)-55)
                result[digest]=[title,url,label,raw[off:off+175]]
                break
        if len(result)>=8: break
    return list(result.values())

import subprocess, sys, json
reader_lock=threading.Semaphore(2)
def extract(data,name):
    ext=os.path.splitext(name)[1].lower().lstrip('.')[:10]
    with reader_lock:
        try:
            proc=subprocess.run([sys.executable,os.path.join(os.path.dirname(__file__),'library_reader.py'),ext],
                env={'PATH':os.environ['PATH'],'LANG':'C.UTF-8','OMP_THREAD_LIMIT':'1','OPENBLAS_NUM_THREADS':'1',
                     **{k:os.environ[k] for k in ('LD_LIBRARY_PATH','TESSDATA_PREFIX') if k in os.environ}},
                input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=46,check=True)
            return json.loads(proc.stdout)
        except Exception: return dict(status='empty',pages=[])

SUBFOLDERS = {"STR":["Concrete","Steel","Wood & Masonry","Foundations","Retaining Walls","Structural Reinforcement","Shoring","Balconies & Terraces","Green Roofs","Other"],"CIV":["Drainage & Stormwater","Grading","Municipal Servicing","Roads & Parking","Other"],"GEO":["Site Investigations & Reports","Foundations & Bearing Capacity","Slope Stability & Retaining Walls","Groundwater & Drainage","Laboratory Testing & Soil Properties","Other"],"ARC":["Architectural Plans","Building Code & Permits","Accessibility","Other"],"ENV":["Facade & Masonry","Roofing & Waterproofing","Windows & Curtain Walls","Other"],"REG":["Building Codes","Municipal Requirements","Standards","Other"],"SPEC":["Technical Data Sheets","Specifications","Cost & Estimation","Other"],"REF":["Tender Documents","Typical Details","Reports & Expertise","Other"]}
def choose_subfolder(cat, name, info):
    text = clean(name + ' ' + ' '.join(t[:1200] for _,t in info.get('pages',[])[:5]))
    rules = {
        'STR': [('Green Roofs',r'toit vegetalis|green roof'),('Retaining Walls',r'mur de soutenement|retaining wall'),('Balconies & Terraces',r'balcon|terrasse'),('Shoring',r'etaiement|shoring'),('Foundations',r'fondation|foundation'),('Wood & Masonry',r'maconnerie|masonry|wood|bois'),('Steel',r'acier|steel'),('Concrete',r'beton|concrete'),('Structural Reinforcement',r'renforcement|renforcement')],
        'CIV': [('Drainage & Stormwater',r'drain|pluvial|stormwater|ruissellement'),('Municipal Servicing',r'aqueduc|egout|sewer'),('Roads & Parking',r'stationnement|parking|voirie'),('Grading',r'nivellement|grading')],
        'GEO': [('Slope Stability & Retaining Walls',r'stabilite de talus|slope stability|mur de soutenement'),('Groundwater & Drainage',r'nappes? phreatique|groundwater|hydrogeolog'),('Laboratory Testing & Soil Properties',r'essais? de laboratoire|laboratory testing'),('Foundations & Bearing Capacity',r'capacite portante|bearing capacity')],
        'ARC': [('Accessibility',r'accessibilite|accessibility'),('Building Code & Permits',r'permis|building code'),('Architectural Plans',r'plan|drawing')],
        'ENV': [('Roofing & Waterproofing',r'toiture|roofing|etancheite'),('Windows & Curtain Walls',r'fenetre|curtain wall|mur rideau'),('Facade & Masonry',r'facade|masonry')],
        'REG': [('Municipal Requirements',r'municipal|ville de|urbanisme'),('Building Codes',r'code de construction|building code'),('Standards',r'csa|norme|standard')],
        'SPEC': [('Technical Data Sheets',r'fiche technique|datasheet|product data'),('Cost & Estimation',r'estimation|estimate|cout'),('Specifications',r'devis|specification')],
        'ESA': [('Phase I Environmental Site Assessments',r'phase i esa|phase 1 esa|phase i environmental|phase 1 environmental'),('Phase II & Site Investigations',r'phase ii esa|phase 2 esa|phase ii environmental|phase 2 environmental'),('Contamination & Remediation',r'contamination|remediation|decontamination')],
        'REF': [('Tender Documents',r'appel d.offres|tender'),('Typical Details',r'detail|typical'),('Reports & Expertise',r'rapport|report|expertise')]}
    if cat == 'GEO' and re.search(r'rapport geotechnique|geotechnical report|rapport de sol',clean(name)):
        return 'Site Investigations & Reports'
    return next((folder for folder,pattern in rules.get(cat,[]) if re.search(pattern,text)), 'Site Investigations & Reports' if cat == 'GEO' else 'Other')

def install(app, ods):
    key = os.environ.get('METRA_LIBRARY_KEY')
    if not key:
        return
    def db():
        con = sqlite3.connect(os.path.join(ods.DATA_DIR,'engineering_library.sqlite'),timeout=20)
        con.execute('create table if not exists docs (digest text primary key, title text, url text, keywords text)')
        con.execute('create table if not exists library_pages(digest text,label text,raw text,body text)')
        con.execute('create index if not exists lib_doc on library_pages(digest)')
        con.execute("update docs set title=replace(title,'STR-f395c5ea1e0fd8da_','ENV-f395c5ea1e0fd8da_'), url=replace(replace(url,'/01%20-%20Structural/Other/','/09%20-%20Environmental/Phase%20I%20Environmental%20Site%20Assessments/'),'STR-f395c5ea1e0fd8da_','ENV-f395c5ea1e0fd8da_') where digest like 'f395c5ea1e0fd8da%'")
        con.execute("update docs set url=replace(url, '/03%20-%20Geotechnical/GEO-7900b8c121c6efd6_', '/03%20-%20Geotechnical/Site%20Investigations%20%26%20Reports/GEO-7900b8c121c6efd6_') where digest like '7900b8c121c6efd6%'")
        return con

    @app.post('/library/v1/<op>')
    def library(op):
        if not hmac.compare_digest(request.headers.get('Authorization','').encode(), ('Bearer '+key).encode()):
            return '',403
        if op == 'logo':
            import io
            from PIL import Image
            img = Image.open(ods.LOGOS['metra']).convert('RGBA')
            img.thumbnail((440,440))
            bg = Image.new('RGB',(512,512),'white')
            bg.paste(img,((512-img.width)//2,(512-img.height)//2),img)
            out = io.BytesIO()
            bg.save(out,'JPEG',quality=95)
            return out.getvalue(),200,{'Content-Type':'image/jpeg'}
        if op=='reader':
            import io
            from PIL import Image,ImageDraw,ImageFont
            import reportlab
            img=Image.new('RGB',(900,180),'white')
            font=ImageFont.truetype(os.path.join(os.path.dirname(reportlab.__file__),'fonts','Vera.ttf'),48)
            ImageDraw.Draw(img).text((30,45),'Geotechnical borehole test',font=font,fill='black')
            b=io.BytesIO()
            img.save(b,'PDF')
            out=extract(b.getvalue(),'sample.pdf')
            return jsonify(ok=classify_text(' '.join(t for _,t in out['pages']))=='GEO')
        if op == 'probe':
            con = db()
            con.close()
            root = ods.get_onedrive_item(ods.graph_access_token(),ods.EMAIL_SENDER,ROOT)
            return jsonify(ok=bool(ods.ALLOWED_USERS and 'folder' in root))
        uid = request.args.get('uid','')
        if not uid.isdigit():
            return '',403
        uid = int(uid)
        if op == 'owners':
            return jsonify(ids=sorted(ods.ALLOWED_USERS)) if uid in ods.ALLOWED_USERS else ('',403)
        if op == 'request':
            name = request.args.get('name','').strip()[:90]
            if not name:
                return '',400
            con = db()
            try:
                con.execute('create table if not exists library_access (uid integer primary key, name text, status text)')
                current = con.execute('select status from library_access where uid=?',(uid,)).fetchone()
                if not current:
                    con.execute('insert into library_access values(?,?,?)',(uid,name,'pending'))
                    con.commit()
                return jsonify(status=current[0] if current else 'pending',new=current is None,owners=sorted(ods.ALLOWED_USERS) if current is None else [])
            finally:
                con.close()
        if op in ('approve','deny'):
            if uid not in ods.ALLOWED_USERS: return '',403
            target = request.args.get('target','')
            if not target.isdigit() or int(target) in ods.ALLOWED_USERS: return '',400
            con = db()
            try:
                con.execute('create table if not exists library_access (uid integer primary key, name text, status text)')
                row = con.execute('select name,status from library_access where uid=?',(int(target),)).fetchone()
                if not row or row[1]!='pending': return '',404
                con.execute('update library_access set status=? where uid=?',('approved' if op=='approve' else 'denied',int(target)))
                con.commit()
                return jsonify(status='approved' if op=='approve' else 'denied',name=row[0])
            finally:
                con.close()
        if uid not in ods.ALLOWED_USERS:
            con = db()
            try:
                con.execute('create table if not exists library_access (uid integer primary key, name text, status text)')
                if con.execute('select status from library_access where uid=?',(uid,)).fetchone() != ('approved',):
                    return '',403
            finally:
                con.close()
        if op == 'auth':
            return jsonify(ok=True)
        if op == 'search':
            con=db()
            try:
                hits=lookup(con,request.args.get('q','')[:180])
                return jsonify(items=[r[:2] for r in hits],hits=hits)
            finally:
                con.close()
        if (op != 'analyze' and (op != 'save' or request.args.get('cat') not in CATS)) or not 0 < (request.content_length or 0) <= 20000000:
            return '',400
        cat = request.args.get('cat')
        original = request.args.get('name','')[:200]
        note = request.args.get('note','')[:500]
        data = request.get_data()
        digest = hashlib.sha256(data).hexdigest()
        info=extract(data,original)
        if op=='analyze':
            body=' '.join(t for _,t in info['pages'])
            return jsonify(cat=classify_text(body+' '+original+' '+note),status=info['status'],count=len(info['pages']))
        name = re.sub(r'[^\w .()-]','_',original).strip(' .') or 'document'
        stem, ext = os.path.splitext(name)
        ref = re.search(r'\bODS\d{2}-\d{3,5}(?:-[A-Z0-9]{2,8}){0,3}',note.upper())
        title = cat+'-'+digest[:16]+'_'+(ref.group()+'_' if ref else '')+stem[:94]+ext[:14]
        with lock:
            con = db()
            try:
                hit = con.execute('select title,url from docs where digest=?',(digest,)).fetchone()
                def index_pages():
                    con.executemany('insert into library_pages values(?,?,?,?)',
                        ((digest,label,raw,clean(raw)) for label,raw in info['pages']))
                if hit:
                    if not con.execute('select 1 from library_pages where digest=?',(digest,)).fetchone():
                        try:
                            index_pages()
                            con.commit()
                        except Exception:
                            con.rollback()
                            ods.logger.exception('Metra Library reindex failed')
                    return jsonify(title=hit[0],url=hit[1],duplicate=True,status=info['status'])
                token = ods.graph_access_token()
                owner = ods.EMAIL_SENDER
                parent = ROOT
                for folder in (LIB,CATS[cat],choose_subfolder(cat, original, info)):
                    ods.create_onedrive_folder(token,owner,parent,folder)
                    parent += '/'+folder
                path = parent+'/'+title
                url = ods.onedrive_user_url(owner,'root:/'+quote(path,safe='/'))
                headers = {'Authorization':'Bearer '+token}
                check = requests.get(url,headers=headers,timeout=8)
                if check.status_code == 404:
                    result = requests.put(url+':/content',headers={**headers,'Content-Type':'application/octet-stream','If-None-Match':'*'},data=data,timeout=45)
                    result.raise_for_status()
                    item = result.json()
                else:
                    check.raise_for_status()
                    item = check.json()
                    if item.get('size') != len(data):
                        return '',409
                if item.get('size') != len(data) or not item.get('webUrl','').startswith('https://'):
                    return '',502
                con.execute('insert into docs values(?,?,?,?)',(digest,title,item['webUrl'],norm(' '.join((title,original,note,CATS[cat])))))
                try:
                    index_pages()
                    con.commit()
                    indexed = True
                except Exception:
                    con.rollback()
                    ods.logger.exception('Metra Library index failed after OneDrive upload')
                    indexed = False
                return jsonify(status=info["status"],title=title,url=item['webUrl'],duplicate=False,indexed=indexed)
            finally:
                con.close()

install(app, ods_app)
