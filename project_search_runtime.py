"""Search project, proposal, and invoice records from the bot's existing archives."""

import io
import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata

import openpyxl

import ods_runtime as projects
import proposal_language
from offer_identity import reference as offer_reference

legacy = projects.legacy
BUTTON = '🔎 Recherche générale'
EN_BUTTON = '🔎 Search records'
OLD_BUTTONS = ('🔎 Rechercher un projet', '🔎 Search projects')
PROJECT_ROOT = 'Metra Structure Inc/Projects'
OFFER_ROOT = 'Metra Structure Inc/Offre de service'
INVOICE_ROOT = 'Metra Structure Inc/Financial/Facture'
RESULT_LIMIT = 8
MAX_RESULTS = 80
PREFIX = 'global_search:'
INLINE_PREFIX = 'global_search_inline:'
INLINE_RESULT_MARKER = '🔎 Résultat\n'
_pending = set()
_lock = threading.Lock()
_cache_lock = threading.Lock()
_pin_lock = threading.Lock()
_cache = (0.0, [], False)
_inline_ready = False


def start_inline_shortcut():
    threading.Thread(target=_configure_inline, name='telegram-inline-search', daemon=True).start()


def _configure_inline():
    global _inline_ready
    if not legacy.BOT_TOKEN:
        return
    api = f'https://api.telegram.org/bot{legacy.BOT_TOKEN}'
    try:
        settings = legacy.req.post(f'{api}/setMySettings', json={
            'supports_inline_queries': True,
            'inline_query_placeholder': 'Nom du client ou numéro ODS, P, FAC',
        }, timeout=15).json()
        webhook = legacy.req.get(f'{api}/getWebhookInfo', timeout=15).json()
        current = webhook.get('result') or {}
        if not webhook.get('ok') or not current.get('url'):
            legacy.logger.warning('Telegram inline search webhook could not be inspected')
            return
        updates = list(current.get('allowed_updates') or ['message', 'callback_query'])
        if 'inline_query' not in updates:
            payload = {'url': current['url'], 'allowed_updates': [*updates, 'inline_query'],
                       'drop_pending_updates': False}
            if legacy.WEBHOOK_SECRET:
                payload['secret_token'] = legacy.WEBHOOK_SECRET
            changed = legacy.req.post(f'{api}/setWebhook', json=payload, timeout=15).json()
            if not changed.get('ok'):
                legacy.logger.warning('Telegram inline search webhook rejected: %s', changed.get('description'))
                return
            legacy.logger.info('Telegram webhook now receives inline queries')
        verified = legacy.req.get(f'{api}/getWebhookInfo', timeout=15).json()
        if 'inline_query' not in (verified.get('result') or {}).get('allowed_updates', []):
            legacy.logger.warning('Telegram webhook still excludes inline queries')
            return
        legacy.req.post(f'{api}/setMyCommands', json={'commands': [
            {'command': 'search', 'description': 'Rechercher offres, projets et factures'},
            {'command': 'start', 'description': 'Démarrer et afficher le menu'},
            {'command': 'nouveau', 'description': 'Créer une nouvelle offre'},
            {'command': 'aide', 'description': "Afficher le guide d'utilisation"},
            {'command': 'annuler', 'description': "Annuler l'opération en cours"},
        ]}, timeout=15)
        _inline_ready = bool(settings.get('ok'))
        if not _inline_ready:
            legacy.logger.warning('Telegram inline search settings rejected: %s', settings.get('description'))
            return
        legacy.logger.info('Telegram inline search enabled')
        for chat_id in legacy.ALLOWED_USERS:
            ensure_pinned_search(chat_id)
        cached_records()
    except Exception:
        legacy.logger.exception('Telegram inline search setup failed')


def ensure_pinned_search(chat_id):
    if not _inline_ready or chat_id not in legacy.ALLOWED_USERS:
        return
    with _pin_lock, sqlite3.connect(os.path.join(legacy.DATA_DIR, 'search_pins.sqlite3')) as db:
        db.execute('CREATE TABLE IF NOT EXISTS pins (chat_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, pinned INTEGER NOT NULL)')
        row = db.execute('SELECT message_id, pinned FROM pins WHERE chat_id = ?', (chat_id,)).fetchone()
        if row and row[1]:
            return
        api = f'https://api.telegram.org/bot{legacy.BOT_TOKEN}'
        try:
            if row:
                message_id = row[0]
            else:
                sent = legacy.req.post(f'{api}/sendMessage', json={
                    'chat_id': chat_id, 'text': '🔎 Recherche rapide · nom du client ou numéro',
                    'reply_markup': {'inline_keyboard': [[{
                        'text': '🔎 Rechercher', 'switch_inline_query_current_chat': '',
                    }]]},
                }, timeout=15).json()
                if not sent.get('ok'):
                    legacy.logger.warning('Search shortcut not sent: %s', sent.get('description'))
                    return
                message_id = sent['result']['message_id']
                db.execute('INSERT INTO pins VALUES (?, ?, 0)', (chat_id, message_id))
                db.commit()
            pinned = legacy.req.post(f'{api}/pinChatMessage', json={
                'chat_id': chat_id, 'message_id': message_id, 'disable_notification': True,
            }, timeout=15).json()
            if pinned.get('ok'):
                db.execute('UPDATE pins SET pinned = 1 WHERE chat_id = ?', (chat_id,))
                legacy.logger.info('Telegram search shortcut pinned')
            else:
                legacy.logger.warning('Search shortcut not pinned: %s', pinned.get('description'))
        except Exception:
            legacy.logger.exception('Telegram search shortcut setup failed')


def search_key(value):
    plain = unicodedata.normalize('NFKD', str(value or '').casefold())
    return ''.join(char for char in plain if char.isalnum())


def rank(item, query):
    needle = search_key(query)
    identifiers = [search_key(item.get('reference'))]
    number = re.search(r'(?:ODS|P|FAC)\d{2}[-_ ](\d{2,4})', item.get('reference', ''), re.I)
    if number:
        identifiers.append(search_key(number.group(1)))
    if needle in identifiers:
        return 0
    if needle == search_key(item.get('client')):
        return 1
    if needle in search_key(item.get('client')):
        return 2
    if any(needle in search_key(item.get(field)) for field in ('reference', 'name', 'project', 'description')):
        return 3
    return 4


def find_records(items, query):
    ordered = sorted(enumerate(items), key=lambda pair: (rank(pair[1], query), pair[0]))
    return [item for _, item in ordered if rank(item, query) < 4]


def load_projects(token, sender):
    years = legacy.list_onedrive_children(token, sender, PROJECT_ROOT)
    items = []
    partial = False
    for year in years:
        name = str(year.get('name') or '')
        if year.get('folder') is None or not re.fullmatch(r'20\d{2}', name):
            continue
        try:
            children = legacy.list_onedrive_children(token, sender, f'{PROJECT_ROOT}/{name}')
        except Exception:
            legacy.logger.exception('Project search could not read %s', name)
            partial = True
            continue
        items.extend(child for child in children if child.get('folder') is not None
                     and projects._project_number(child.get('name')))
    items.sort(key=lambda item: item['name'], reverse=True)
    items = projects._invoice_clients_for_all_projects(items) if items else []
    return ([{'kind': 'project', 'name': item['name'],
              'reference': projects._project_number(item['name']),
              'client': projects.confirmed_project_client(item['name']) or item.get('client_name') or '',
              'url': item.get('webUrl') or ''} for item in items], partial)


def load_offers(token, sender):
    offers = {}
    partial = False
    try:
        content = legacy.download_onedrive_path(token, sender, legacy.ODS_LIST_PATH)
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            for sheet in workbook.worksheets:
                if not sheet.title.strip().casefold().startswith('data '):
                    continue
                rows = iter(sheet.values)
                headers = {str(value or '').strip().casefold(): i for i, value in enumerate(next(rows, ()))}
                if 'description' not in headers:
                    continue
                for row in rows:
                    description = str(row[headers['description']] or '').strip()
                    ref = offer_reference(description)
                    if not ref:
                        continue
                    contact = str(row[headers['contact']] or '').strip() if 'contact' in headers else ''
                    project = str(row[headers['project code']] or '').strip() if 'project code' in headers else ''
                    status = str(row[headers['status']] or '').strip() if 'status' in headers else ''
                    offers[ref] = {'kind': 'offer', 'reference': ref, 'name': description,
                                   'client': contact, 'project': project, 'status': status}
        finally:
            workbook.close()
    except Exception:
        legacy.logger.exception('Offer register unavailable for search')
        partial = True
    # Records from before the register was synchronized can still live on the volume.
    for records in legacy.offers_history.values():
        for ref, record in (records or {}).items():
            data = record.get('data') or {}
            key = offer_reference(ref) or offer_reference(data.get('odsNum'))
            if key:
                entry = offers.setdefault(key, {'kind': 'offer', 'reference': key, 'name': key})
                entry['client'] = entry.get('client') or data.get('name') or ''
                entry['project'] = entry.get('project') or record.get('project_folder') or data.get('project_folder') or ''
                entry['status'] = entry.get('status') or record.get('status') or ''
    try:
        archive = legacy.list_onedrive_children(token, sender, OFFER_ROOT)
    except Exception:
        legacy.logger.exception('Offer PDFs unavailable for search links')
        archive = []
        partial = True
    pdfs = {offer_reference(item.get('name')): item for item in archive
            if str(item.get('name') or '').lower().endswith('.pdf')}
    for ref, entry in offers.items():
        pdf = pdfs.get(ref) or {}
        entry['url'] = pdf.get('webUrl') or ''
        entry['path'] = f'{OFFER_ROOT}/{pdf["name"]}' if pdf.get('name') else ''
    return list(offers.values()), partial


def load_invoices(token, owner):
    items = []
    partial = False
    try:
        years = legacy.list_onedrive_children(token, owner, INVOICE_ROOT)
    except Exception:
        # Older installations use a flat Financial folder.
        years = []
        partial = True
    paths = [f'{INVOICE_ROOT}/{year["name"]}' for year in years
             if year.get('folder') is not None and re.fullmatch(r'20\d{2}', str(year.get('name') or ''))]
    paths.append(legacy.INVOICE_FOLDER)
    paths.append('Metra Structure Inc/Financial')
    for path in dict.fromkeys(paths):
        try:
            files = legacy.list_onedrive_children(token, owner, path)
        except Exception:
            legacy.logger.exception('Invoice search could not read %s', path)
            partial = True
            continue
        for file in files:
            filename = str(file.get('name') or '')
            if file.get('folder') is not None or not filename.lower().endswith('.pdf') or not filename.upper().startswith(('FAC', 'FACTURE')):
                continue
            reference = re.search(r'FAC(?:TURE)?\s*[-_ ]?\d{2}\s*[-_ ]\d{1,4}', filename, re.I)
            project = re.search(r'P\d{2}-\d{3}(?:-[A-Z0-9]{2,5})?', filename, re.I)
            items.append({'kind': 'invoice', 'reference': reference.group(0).upper() if reference else filename,
                          'project': project.group(0).upper() if project else '',
                          'name': filename, 'url': file.get('webUrl') or '',
                          'path': f'{path}/{filename}'})
    return items, partial


def load_records():
    config = legacy.microsoft_email_config()
    token = legacy.graph_access_token()
    sender = config['EMAIL_SENDER']
    records, incomplete = [], False
    for label, loader in (('projects', lambda: load_projects(token, sender)),
                          ('offers', lambda: load_offers(token, sender)),
                          ('invoices', lambda: load_invoices(token, legacy.INVOICE_DRIVE_OWNER))):
        try:
            result, partial = loader()
            records.extend(result)
            incomplete |= partial
        except Exception:
            legacy.logger.exception('%s unavailable for search', label)
            incomplete = True
    # Invoice names carry the project reference, while the project index carries
    # the client's name. Match them without downloading sensitive PDF contents.
    clients = {projects._project_number(item.get('project')): item['client']
               for item in records if item.get('client') and item.get('kind') == 'offer'}
    clients.update({item['reference']: item['client'] for item in records
                    if item['kind'] == 'project' and item.get('reference') and item.get('client')})
    try:
        from payment_receipt_runtime import ledger
        invoice_clients = {record['invoice']['filename']: record.get('client') or record['invoice'].get('client')
                           for record in ledger().values() if (record.get('invoice') or {}).get('filename')}
    except Exception:
        legacy.logger.exception('Payment ledger unavailable for search names')
        invoice_clients = {}
    for item in records:
        if item['kind'] == 'invoice':
            number = projects._project_number(item.get('project'))
            item['client'] = clients.get(number) or invoice_clients.get(item['name']) or ''
    linked_projects = {item['reference']: item for item in records if item['kind'] == 'project'}
    for item in records:
        if item['kind'] == 'offer':
            item['linked_project'] = linked_projects.get(projects._project_number(item.get('project')))
    return records, incomplete


def cached_records():
    global _cache
    with _cache_lock:
        if time.monotonic() - _cache[0] > 90:
            records, incomplete = load_records()
            _cache = (time.monotonic(), records, incomplete)
        return _cache[1], _cache[2]


def inline_id(item):
    identity = f"{item['kind']}|{item['name']}|{item.get('path', '')}"
    return hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]


def inline_buttons(item):
    identifier = inline_id(item)
    def button(label, action):
        return {'text': label, 'callback_data': f'{INLINE_PREFIX}{identifier}:{action}'}

    if item['kind'] == 'project':
        return [[button('🧾 Facturation et paiements', 'project')]]
    if item['kind'] == 'invoice':
        return [[button('🧾 Recevoir le PDF ici', 'file')]]
    rows = []
    if item.get('linked_project'):
        rows.append([button('📁 Ouvrir le projet', 'linked')])
    elif not projects._project_number(item.get('project')):
        rows.append([button('✅ Convertir en projet', 'convert')])
    if item.get('path'):
        rows.append([button('📄 Recevoir le PDF ici', 'file')])
    if item.get('status', '').casefold() not in ('accept', 'accepted', 'refused', 'closed'):
        rows.append([button('📬 Suivi de l’offre', 'followup')])
    return rows or [[button('📄 Voir les détails', 'open')]]


def handle_inline_query(query):
    actor_id = (query.get('from') or {}).get('id')
    query_id = query.get('id')
    if not query_id:
        return
    results = []
    text = str(query.get('query') or '').strip()
    if actor_id in legacy.ALLOWED_USERS and len(search_key(text)) >= 2:
        try:
            records, _ = cached_records()
            icons = {'project': '📁', 'offer': '📄', 'invoice': '🧾'}
            for item in find_records(records, text)[:30]:
                title = f"{icons[item['kind']]} {item['reference']} · {item.get('client') or ''}".strip(' ·')
                detail = item.get('name') or item['reference']
                results.append({
                    'type': 'article', 'id': inline_id(item), 'title': title[:100],
                    'description': detail[:120],
                    'input_message_content': {'message_text': f'{INLINE_RESULT_MARKER}{title}\n{detail}'[:400]},
                    'reply_markup': {'inline_keyboard': inline_buttons(item)},
                })
        except Exception:
            legacy.logger.exception('Telegram inline search failed')
    try:
        legacy.req.post(f'https://api.telegram.org/bot{legacy.BOT_TOKEN}/answerInlineQuery',
                        json={'inline_query_id': query_id, 'results': results,
                              'cache_time': 0, 'is_personal': True}, timeout=15)
    except Exception:
        legacy.logger.exception('Telegram inline results failed')


def handle_inline_choice(chat_id, uid, send, data):
    parts = data[len(INLINE_PREFIX):].split(':')
    if len(parts) != 2:
        return
    identifier, action = parts
    try:
        records, incomplete = cached_records()
    except Exception:
        legacy.logger.exception('Telegram inline selection failed')
        send('Impossible de retrouver le résultat. Réessayez la recherche.',
             'Unable to retrieve the result. Search again.')
        return
    item = next((record for record in records if inline_id(record) == identifier), None)
    if not item:
        send('Résultat expiré. Relancez la recherche.', 'Result expired. Search again.')
        return
    key = secrets.token_hex(4)
    session = legacy.user_data.setdefault(uid, {})
    session['global_search'] = {'key': key, 'query': item['reference'], 'total': 1,
                                'matches': [item], 'incomplete': incomplete}
    legacy.save_user_data()
    handle_choice(chat_id, uid, send, {'data': f'{PREFIX}{key}:{action}:0'})


def show_results(chat_id, uid, send, page=0):
    selection = legacy.user_data.get(uid, {}).get('global_search') or {}
    matches = selection.get('matches') or []
    key = selection.get('key')
    start = page * RESULT_LIMIT
    if not key or start >= len(matches):
        send('Cette recherche a expiré. Lancez une nouvelle recherche.',
             'This search expired. Start a new search.')
        return
    fr = f'🔎 {selection["total"]} résultat(s) pour « {selection["query"]} »\nChoisissez un résultat :'
    en = f'🔎 {selection["total"]} result(s) for “{selection["query"]}”\nChoose a result:'
    rows = []
    icons = {'project': '📁', 'offer': '📄', 'invoice': '🧾'}
    for index in range(start, min(start + RESULT_LIMIT, len(matches))):
        item = matches[index]
        label = f"{icons[item['kind']]} {item['reference']}"
        if item.get('client'):
            label += f" · {item['client']}"
        rows.append([{'text': label[:65], 'callback_data': f'{PREFIX}{key}:open:{index}'}])
    navigation = []
    if page:
        navigation.append({'text': '◀️', 'callback_data': f'{PREFIX}{key}:page:{page - 1}'})
    if start + RESULT_LIMIT < len(matches):
        navigation.append({'text': '▶️', 'callback_data': f'{PREFIX}{key}:page:{page + 1}'})
    if navigation:
        rows.append(navigation)
    if selection.get('incomplete'):
        fr += '\nCertains dossiers sont temporairement indisponibles.'
        en += '\nSome folders are temporarily unavailable.'
    if selection['total'] > MAX_RESULTS:
        fr += f'\n{MAX_RESULTS} premiers résultats affichés. Précisez votre recherche.'
        en += f'\nShowing the first {MAX_RESULTS} results. Narrow your search.'
    send(fr, en, rows)


def show_item(chat_id, uid, send, item, key, index):
    kind = item['kind']
    reference = item['reference']
    back = {'text': '◀️ Résultats', 'callback_data': f'{PREFIX}{key}:back:{index // RESULT_LIMIT}'}
    if kind == 'project':
        folder = item['name']
        fr = f'📁 Projet {reference}\nClient : {item.get("client") or "—"}\nDossier : {folder}'
        en = f'📁 Project {reference}\nClient: {item.get("client") or "—"}\nFolder: {folder}'
        rows = [[{'text': '🧾 Facturation et paiements', 'callback_data': f'{PREFIX}{key}:project:{index}'}]]
    elif kind == 'offer':
        fr = (f'📄 Offre {reference}\nClient : {item.get("client") or "—"}\n'
              f'Statut : {item.get("status") or "—"}\nDescription : {item["name"]}')
        en = (f'📄 Proposal {reference}\nClient: {item.get("client") or "—"}\n'
              f'Status: {item.get("status") or "—"}\nDescription: {item["name"]}')
        rows = [[{'text': '📄 Recevoir le PDF ici', 'callback_data': f'{PREFIX}{key}:file:{index}'}]] if item.get('path') else []
        linked = item.get('linked_project')
        if linked:
            fr += f'\nProjet associé : {linked["reference"]}'
            en += f'\nLinked project: {linked["reference"]}'
            rows.append([{'text': '📁 Ouvrir le projet', 'callback_data': f'{PREFIX}{key}:linked:{index}'}])
        elif not projects._project_number(item.get('project')):
            rows.append([{'text': '✅ Convertir en projet', 'callback_data': f'{PREFIX}{key}:convert:{index}'}])
        if item.get('status', '').casefold() not in ('accept', 'accepted', 'refused', 'closed'):
            rows.append([{'text': '📬 Suivi de l’offre', 'callback_data': f'{PREFIX}{key}:followup:{index}'}])
    else:
        fr = f'🧾 Facture {reference}\nClient : {item.get("client") or "—"}\nFichier : {item["name"]}'
        en = f'🧾 Invoice {reference}\nClient: {item.get("client") or "—"}\nFile: {item["name"]}'
        rows = [[{'text': '🧾 Recevoir le PDF ici', 'callback_data': f'{PREFIX}{key}:file:{index}'}]]
    rows.append([back])
    history = legacy.offers_history.get(uid, {}).get(reference) or {}
    message_id = history.get('origin_message_id') if history.get('origin_chat_id') == chat_id else None
    send(fr, en, rows, reply_to=message_id if kind == 'offer' else None)


def handle_choice(chat_id, uid, send, callback):
    data = str(callback.get('data') or '')
    parts = data.split(':')
    if len(parts) != 4 or not parts[3].isdigit():
        return
    _, key, action, number = parts
    selection = legacy.user_data.get(uid, {}).get('global_search') or {}
    if selection.get('key') != key:
        send('Cette recherche a expiré. Lancez une nouvelle recherche.',
             'This search expired. Start a new search.')
        return
    if action in ('page', 'back'):
        show_results(chat_id, uid, send, int(number))
        return
    index = int(number)
    matches = selection.get('matches') or []
    if index >= len(matches):
        send('Résultat introuvable. Lancez une nouvelle recherche.',
             'Result unavailable. Start a new search.')
        return
    item = matches[index]
    if action == 'open':
        show_item(chat_id, uid, send, item, key, index)
    elif action == 'file' and item['kind'] in ('offer', 'invoice') and item.get('path'):
        try:
            owner = (legacy.microsoft_email_config()['EMAIL_SENDER'] if item['kind'] == 'offer'
                     else legacy.INVOICE_DRIVE_OWNER)
            content = legacy.download_onedrive_path(legacy.graph_access_token(), owner, item['path'])
            legacy.tg_doc(chat_id, io.BytesIO(content), item['name'] if item['kind'] == 'invoice'
                          else f'{item["reference"]}.pdf', item['reference'])
        except Exception:
            legacy.logger.exception('Search result PDF download failed')
            send('Impossible de récupérer ce PDF. Réessayez plus tard.',
                 'Unable to retrieve this PDF. Try again later.')
    elif action in ('project', 'linked') and (item['kind'] == 'project' or item.get('linked_project')):
        chosen = item if item['kind'] == 'project' else item['linked_project']
        session = legacy.user_data.setdefault(uid, {})
        choice_id = secrets.token_hex(6)
        session.setdefault('invoice_project_choices', {})[choice_id] = {
            'folder': chosen['name'], 'web_url': chosen.get('url') or '',
            'client': chosen.get('client') or ''}
        legacy.save_user_data()
        projects.select_onedrive_project(chat_id, uid, choice_id)
    elif action == 'convert' and item['kind'] == 'offer':
        if projects._project_number(item.get('project')):
            send('Cette offre porte déjà un numéro de projet. Recherchez ce numéro pour ouvrir le projet.',
                 'This proposal already has a project number. Search that number to open the project.')
            return
        import offer_followup_runtime as followup
        send(f'🔎 Récupération de l’offre {item["reference"]}…',
             f'🔎 Retrieving proposal {item["reference"]}…')
        legacy.executor.submit(followup._confirm_conversion_from_followup, chat_id, uid,
                               {'reference': item['reference']})
    elif action == 'followup' and item['kind'] == 'offer':
        try:
            import offer_followup_runtime as followup
            offer = next((dict(row) for row in followup.load_open_offers()
                          if row['reference'] == item['reference']), None)
            if not offer:
                send('Cette offre n’est plus dans le suivi des offres ouvertes.',
                     'This proposal is no longer in the open proposal follow-up list.')
                return
            session = legacy.user_data.setdefault(uid, {})
            session['offer_followup_selected'] = offer
            session['offer_followup_month'] = followup._month_key(offer.get('date'))
            legacy.save_user_data()
            followup.show_offer(chat_id, uid)
        except Exception:
            legacy.logger.exception('Search offer follow-up failed')
            send('Impossible d’ouvrir le suivi. Réessayez plus tard.',
                 'Unable to open follow-up. Try again later.')


def handle(update):
    inline_query = update.get('inline_query') or {}
    if inline_query:
        handle_inline_query(inline_query)
        return True
    message = update.get('message') or {}
    callback = update.get('callback_query') or {}
    actor = (callback or message).get('from') or {}
    actor_id = actor.get('id')
    chat = (callback.get('message') or message).get('chat') or {}
    chat_id = chat.get('id')
    callback_data = str(callback.get('data') or '')
    if not chat_id and callback_data.startswith(INLINE_PREFIX):
        chat_id = actor_id
    if not chat_id or chat.get('type', 'private') != 'private' or actor_id not in legacy.ALLOWED_USERS:
        return False

    uid = str(actor_id)
    prefs = proposal_language.PREFERENCES.get(uid, {})
    english = prefs.get('language', legacy.user_data.get(uid, {}).get('language')) == 'en'

    def send(fr, en, buttons=None, reply_to=None):
        token = proposal_language.LANGUAGE.set('fr')
        try:
            body = en if english else fr
            if isinstance(reply_to, int) and reply_to > 0:
                try:
                    response = legacy.req.post(
                        f'https://api.telegram.org/bot{legacy.BOT_TOKEN}/sendMessage',
                        json={'chat_id': chat_id, 'text': body,
                              'reply_markup': {'inline_keyboard': buttons or []},
                              'reply_parameters': {'message_id': reply_to,
                                                   'allow_sending_without_reply': True}},
                        timeout=15)
                    if response.status_code == 200:
                        return True
                except Exception:
                    legacy.logger.exception('Unable to quote original offer message')
            return legacy.tg(chat_id, body, buttons)
        finally:
            proposal_language.LANGUAGE.reset(token)

    if callback_data.startswith((PREFIX, INLINE_PREFIX)):
        try:
            legacy.req.post(
                f'https://api.telegram.org/bot{legacy.BOT_TOKEN}/answerCallbackQuery',
                json={'callback_query_id': callback.get('id')}, timeout=3)
        except Exception:
            legacy.logger.exception('Search callback acknowledgement failed')
        if callback_data.startswith(INLINE_PREFIX):
            handle_inline_choice(chat_id, uid, send, callback_data)
        else:
            handle_choice(chat_id, uid, send, callback)
        return True

    text = str(message.get('text') or '').strip()
    if text.startswith(INLINE_RESULT_MARKER):
        with _lock:
            _pending.discard(chat_id)
        return True
    command, _, argument = text.partition(' ')
    if text in (BUTTON, EN_BUTTON, *OLD_BUTTONS) or command in ('/rechercher', '/search'):
        if text in (BUTTON, EN_BUTTON, *OLD_BUTTONS):
            argument = ''
        with _lock:
            _pending.discard(chat_id)
            if not search_key(argument):
                _pending.add(chat_id)
        if not search_key(argument):
            if not send('🔎 Entrez un nom de client, un numéro de projet, d’offre ODS ou de facture.',
                        '🔎 Enter a client name, project number, ODS proposal number, or invoice number.'):
                with _lock:
                    _pending.discard(chat_id)
            return True
        query = argument
    else:
        with _lock:
            if chat_id not in _pending:
                return False
            _pending.discard(chat_id)
        labels = {cell['text'] for row in legacy.main_menu()['keyboard'] for cell in row}
        with proposal_language._LOCK:
            labels.update(proposal_language._CACHE.get(label, label) for label in tuple(labels))
        if callback or not text or text.startswith('/') or text in labels:
            return False
        query = text

    if len(search_key(query)) < 2:
        send('Entrez au moins deux caractères. Touchez 🔎 Recherche générale pour réessayer.',
             'Enter at least two characters. Tap 🔎 Search records to try again.')
        return True
    try:
        items, unavailable = cached_records()
    except Exception:
        legacy.logger.exception('Search failed')
        send('Les archives sont indisponibles. Réessayez dans un instant.',
             'The archive is unavailable. Try again in a moment.')
        return True
    matches = find_records(items, query)
    if not matches:
        fr = 'Aucun résultat. Essayez le nom de famille ou un numéro complet.'
        en = 'No results. Try a last name or full reference number.'
        if unavailable:
            fr += '\nUne partie des archives est momentanément indisponible.'
            en += '\nSome archive folders are temporarily unavailable.'
        send(fr, en)
        return True
    session = legacy.user_data.setdefault(uid, {})
    session['global_search'] = {'key': secrets.token_hex(4), 'query': query,
                                'matches': matches[:MAX_RESULTS], 'total': len(matches),
                                'incomplete': unavailable}
    legacy.save_user_data()
    show_results(chat_id, uid, send)
    return True
