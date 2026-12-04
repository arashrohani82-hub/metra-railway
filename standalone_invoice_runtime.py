"""Private generation of a standalone, separately approved project invoice."""
import hashlib
import io
import json
import re
import secrets
import sqlite3
import time
import threading
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import app as legacy
import ods_runtime
import invoice_preview_runtime as preview

PREFIX = 'xinv:'
SESSIONS = {}
LOCK = threading.RLock()
TTL = 30 * 60


def entry_button():
    return {'text': '➕ Facture · service hors mandat', 'callback_data': PREFIX + 'start'}


def _session_button(label, action, state):
    return {'text': label, 'callback_data': f'{PREFIX}{action}:{state["key"]}'}


def _today():
    return datetime.now(ZoneInfo('America/Toronto')).date()


def _project(code):
    match = re.fullmatch(r'P(\d{2})-\d{3}(?:-[A-Z0-9]{2,5})?', code.upper())
    if not match:
        raise ValueError('Entrez un code de projet complet, par exemple P26-901-ABC.')
    cfg = legacy.microsoft_email_config()
    sender, token = cfg['EMAIL_SENDER'], legacy.graph_access_token()
    year = f'20{match[1]}'
    root = f'Metra Structure Inc/Projects/{year}'
    choices = [str(item.get('name') or '') for item in legacy.list_onedrive_children(token, sender, root)
               if item.get('folder') is not None
               and re.match(rf'^{re.escape(code)}(?:[-_]|$)', str(item.get('name') or ''), re.I)]
    if len(choices) != 1:
        raise ValueError('Projet introuvable ou ambigu. Vérifiez le code complet dans OneDrive.')
    folder = choices[0]
    _, record = ods_runtime._find_history_by_project_folder(folder)
    history = (record or {}).get('data') or {}
    recovered = ods_runtime.recover_project_metadata_from_onedrive(folder)
    # Do not carry over the contract price, scope, ODS state, or receipt state.
    data = {key: recovered.get(key) or history.get(key) or '' for key in ('name', 'addr', 'phone', 'email')}
    data['name'] = ods_runtime.confirmed_project_client(folder) or data['name']
    data['project_address'] = recovered.get('project_address') or history.get('project_address') or data['addr']
    data['project_folder'] = folder
    data['extra_service'] = True
    return data


def _next_contact_or_amount(chat_id, state):
    data = state['data']
    fields = (('name', 'le nom de facturation'), ('addr', 'l’adresse de facturation'),
              ('project_address', 'l’adresse du chantier'))
    for key, label in fields:
        if not str(data.get(key) or '').strip():
            state['step'] = 'contact'
            state['field'] = key
            legacy.tg(chat_id, f'Entrez {label}.')
            return
    if state.get('amount'):
        _preview(chat_id, state)
        return
    state['step'] = 'amount'
    legacy.tg(chat_id, '💵 Entrez le montant convenu avant taxes pour ce service seulement.')


def _preview(chat_id, state):
    data = state['data']
    data['service_lines'] = [f"{state['service']} du {state['service_date']}"]
    data['price'] = float(state['amount'])
    file, values, _ = legacy.generate_invoice_pdf(
        data, None, fixed_amount=data['price'], logo_path=legacy.LOGOS['metra'], invoice_date=_today())
    state.update(step='preview', key=secrets.token_hex(12), expires=time.monotonic() + TTL)
    legacy.tg_doc(chat_id, io.BytesIO(file), 'APERÇU-SERVICE-HORS-MANDAT.pdf',
                  'Aperçu interne seulement. Aucun numéro réservé, aucun envoi au client.')
    buttons = [[_session_button('✅ Approuver et archiver (sans envoi)', 'approve', state)],
               [_session_button('🗓 Modifier la date', 'date', state),
                _session_button('💵 Modifier le montant', 'amount', state)],
               [_session_button('✏️ Modifier nom et adresses', 'edit_contact', state)],
               [_session_button('❌ Annuler', 'cancel', state)]]
    legacy.tg(chat_id, f"Projet : {data['project_folder']}\n"
              f"Service : {data['service_lines'][0]}\nClient : {data['name']}\n"
              f"Facturation : {data['addr']}\nChantier : {data['project_address']}\n\n"
              f"Avant taxes : {values['subtotal']:,.2f} $ CAD\nTotal : {values['total']:,.2f} $ CAD",
              buttons)


def _approval_db():
    database = sqlite3.connect(Path(legacy.DATA_DIR) / 'standalone_invoice_approvals.sqlite3')
    database.execute('''CREATE TABLE IF NOT EXISTS approvals (
                        preview TEXT PRIMARY KEY, identity TEXT UNIQUE NOT NULL,
                        status TEXT NOT NULL, filename TEXT NOT NULL)''')
    return database


def _approve(chat_id, state):
    if not legacy.invoice_creation_lock.acquire(blocking=False):
        legacy.tg(chat_id, 'Une facture est déjà en cours de création. Réessayez dans un instant.')
        return
    try:
        key, data = state['key'], state['data']
        details = [data['project_folder'].casefold(), state['amount'],
                   ' '.join(' '.join(data['service_lines']).casefold().split())]
        identity = hashlib.sha256(json.dumps(details).encode()).hexdigest()
        with closing(_approval_db()) as db:
            saved = db.execute('SELECT status, filename FROM approvals WHERE preview=? OR identity=?',
                               (key, identity)).fetchone()
            if saved:
                if saved[0] == 'archived':
                    legacy.tg(chat_id, f'✅ Déjà archivée : {saved[1]}. Rien n’a été envoyé au client.')
                else:
                    legacy.tg(chat_id, f'Veuillez vérifier {saved[1]} dans OneDrive avant toute nouvelle tentative.')
                return

            # This is the same financial collection and sequence as regular invoices,
            # but an incomplete scan must not fall back to an available-looking number.
            invoice_date = _today()
            number = preview._original_next_invoice_number(
                preview.financial_invoice_items(strict=True), year=invoice_date.strftime('%y'))
            filename = legacy.invoice_filename(number, data, invoice_date=invoice_date)
            output, _, _ = legacy.generate_invoice_pdf(data, number, fixed_amount=float(state['amount']),
                                                         logo_path=legacy.LOGOS['metra'], invoice_date=invoice_date)
            token = legacy.graph_access_token()
            owner = legacy.INVOICE_DRIVE_OWNER
            with db:
                db.execute('INSERT INTO approvals VALUES (?, ?, ?, ?)', (key, identity, 'writing', filename))
            legacy.upload_onedrive_path(token, owner, f'{legacy.INVOICE_FOLDER}/{filename}', output, 'application/pdf')
            with db:
                db.execute('UPDATE approvals SET status=? WHERE preview=?', ('archived', key))
            state['step'] = 'archived'
            try:
                project_year = f'20{data["project_folder"][1:3]}'
                folder = f'Metra Structure Inc/Projects/{project_year}/{data["project_folder"]}/Correspondence'
                project_owner = legacy.microsoft_email_config()['EMAIL_SENDER']
                legacy.upload_onedrive_path(token, project_owner, f'{folder}/{filename}', output, 'application/pdf')
            except Exception:
                legacy.logger.exception('Standalone invoice project copy failed')
                legacy.tg(chat_id, '⚠️ La facture est archivée dans Financial, mais la copie du projet doit être vérifiée.')
            legacy.tg_doc(chat_id, io.BytesIO(output), filename,
                          '✅ Facture archivée. Aucun courriel ni message au client.')
    finally:
        legacy.invoice_creation_lock.release()


def _ack(callback):
    if callback.get('id'):
        try:
            legacy.req.post(f'https://api.telegram.org/bot{legacy.BOT_TOKEN}/answerCallbackQuery',
                            json={'callback_query_id': callback['id']}, timeout=3)
        except Exception:
            pass


def handle(update):
    cb = (update or {}).get('callback_query') or {}
    msg = cb.get('message') or (update or {}).get('message') or {}
    actor = (cb.get('from') or msg.get('from') or {}).get('id')
    chat = msg.get('chat') or {}
    chat_id = chat.get('id')
    action = str(cb.get('data') or '')
    text = str(msg.get('text') or '').strip() if not cb else ''
    session_id = (actor, chat_id)
    with LOCK:
        state = SESSIONS.get(session_id)
        prefixed = action.startswith(PREFIX)
        if not prefixed and (not state or not text):
            return False
        if actor not in legacy.ALLOWED_USERS or chat.get('type') != 'private':
            if prefixed:
                legacy.tg(chat_id, 'Ouvrez Facturation dans votre conversation privée avec le bot.')
            return prefixed
        if not prefixed and (text.startswith('/') or text in {
                '🧾 Facturation', '📝 Nouvelle offre', '📬 Suivi offres', '📨 Suivi des factures'}):
            SESSIONS.pop(session_id, None)
            return False
        _ack(cb)
        if action == PREFIX + 'start':
            if state and state.get('step') == 'preview' and state.get('expires', 0) >= time.monotonic():
                legacy.tg(chat_id, 'Approuvez ou annulez d’abord l’aperçu en cours.')
                return True
            SESSIONS[session_id] = {'step': 'project', 'key': secrets.token_hex(12), 'expires': time.monotonic() + TTL}
            legacy.tg(chat_id, '➕ Service hors mandat\n\nEntrez le code du projet OneDrive, même s’il est soldé. /menu pour annuler.')
            return True
        if not state or state.get('expires', 0) < time.monotonic():
            if prefixed or state:
                legacy.tg(chat_id, 'Cette saisie a expiré. Rouvrez Facturation → Service hors mandat.')
            SESSIONS.pop(session_id, None)
            return True
        try:
            step = state['step']
            if prefixed:
                operation, _, key = action[len(PREFIX):].partition(':')
                if key != state['key']:
                    legacy.tg(chat_id, 'Ce bouton est périmé. Utilisez le dernier aperçu.')
                elif operation == 'approve' and step in {'preview', 'archived'}:
                    _approve(chat_id, state)
                elif operation == 'cancel' and step == 'preview':
                    SESSIONS.pop(session_id, None)
                    legacy.tg(chat_id, 'Brouillon annulé. Aucun numéro réservé.')
                elif operation == 'visit' and step == 'service':
                    state.update(service='Visite de chantier', step='date')
                    legacy.tg(chat_id, '🗓 Date de la visite ?', [[_session_button('Aujourd’hui', 'today', state)]])
                elif operation == 'other' and step == 'service':
                    state['step'] = 'description'
                    legacy.tg(chat_id, 'Décrivez ce service hors mandat en une courte ligne.')
                elif operation == 'today' and step == 'date':
                    state['service_date'] = _today().isoformat()
                    _next_contact_or_amount(chat_id, state)
                elif operation == 'date' and step == 'preview':
                    state.update(step='date', key=secrets.token_hex(12))
                    legacy.tg(chat_id, 'Entrez la date du service (AAAA-MM-JJ).',
                              [[_session_button('Aujourd’hui', 'today', state)]])
                elif operation == 'amount' and step == 'preview':
                    state.update(step='amount', key=secrets.token_hex(12))
                    legacy.tg(chat_id, 'Entrez le nouveau montant avant taxes.')
                elif operation == 'edit_contact' and step == 'preview':
                    for field in ('name', 'addr', 'project_address'):
                        state['data'].pop(field, None)
                    state['key'] = secrets.token_hex(12)
                    _next_contact_or_amount(chat_id, state)
                else:
                    legacy.tg(chat_id, 'Ce bouton ne correspond plus à l’étape en cours.')
                return True
            if step == 'project':
                state['data'] = _project(text)
                state['step'] = 'service'
                legacy.tg(chat_id, f"Projet : {state['data']['project_folder']}\nChoisissez le service.",
                          [[_session_button('Visite de chantier', 'visit', state),
                            _session_button('Autre service', 'other', state)]])
            elif step == 'description':
                if len(text) > 180 or '\n' in text:
                    raise ValueError('Entrez une seule ligne, 180 caractères au maximum.')
                state.update(service=text, step='date')
                legacy.tg(chat_id, 'Entrez la date du service (AAAA-MM-JJ).',
                          [[_session_button('Aujourd’hui', 'today', state)]])
            elif step == 'date':
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
                    raise ValueError('Entrez la date au format AAAA-MM-JJ.')
                state['service_date'] = date.fromisoformat(text).isoformat()
                _next_contact_or_amount(chat_id, state)
            elif step == 'contact':
                if len(text) > 220:
                    raise ValueError('Limitez cette information à 220 caractères.')
                state['data'][state['field']] = text
                _next_contact_or_amount(chat_id, state)
            elif step == 'amount':
                raw = re.sub(r'\s+', '', text)
                if not re.fullmatch(r'\d{1,9}(?:[.,]\d{1,2})?\$?', raw):
                    raise ValueError('Montant invalide. Exemple : 450 ou 450,50.')
                amount = legacy.parse_amount(raw)
                if amount <= 0:
                    raise ValueError('Le montant doit être supérieur à zéro.')
                state['amount'] = str(amount)
                _preview(chat_id, state)
            elif step == 'preview':
                legacy.tg(chat_id, 'Vérifiez l’aperçu et utilisez ses boutons.')
            else:
                return False
        except ValueError as exc:
            legacy.tg(chat_id, f'⚠️ {exc}')
        except Exception:
            legacy.logger.exception('Standalone invoice workflow failed')
            legacy.tg(chat_id, 'Opération interrompue. Si vous avez approuvé, vérifiez Financial avant de recommencer. Aucun envoi au client.')
        return True
