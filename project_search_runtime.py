"""Search project, proposal, and invoice records from the bot's existing archives."""

import io
import re
import threading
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
_pending = set()
_lock = threading.Lock()


def install_menu():
    previous = legacy.main_menu

    def menu():
        markup = previous()
        return {**markup, 'keyboard': [[{'text': BUTTON}], *markup['keyboard']]}

    legacy.main_menu = menu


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
    pdfs = {offer_reference(item.get('name')): item.get('webUrl') for item in archive
            if str(item.get('name') or '').lower().endswith('.pdf')}
    for ref, entry in offers.items():
        entry['url'] = pdfs.get(ref) or ''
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
                          'name': filename, 'url': file.get('webUrl') or ''})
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
    return records, incomplete


def handle(update):
    message = update.get('message') or {}
    callback = update.get('callback_query') or {}
    actor = (callback or message).get('from') or {}
    actor_id = actor.get('id')
    chat = (callback.get('message') or message).get('chat') or {}
    chat_id = chat.get('id')
    if not chat_id or chat.get('type', 'private') != 'private' or actor_id not in legacy.ALLOWED_USERS:
        return False

    uid = str(actor_id)
    prefs = proposal_language.PREFERENCES.get(uid, {})
    english = prefs.get('language', legacy.user_data.get(uid, {}).get('language')) == 'en'

    def send(fr, en, buttons=None):
        token = proposal_language.LANGUAGE.set('fr')
        try:
            return legacy.tg(chat_id, en if english else fr, buttons)
        finally:
            proposal_language.LANGUAGE.reset(token)

    text = str(message.get('text') or '').strip()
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
        items, unavailable = load_records()
    except Exception:
        legacy.logger.exception('Search failed')
        send('Les archives sont indisponibles. Réessayez dans un instant.',
             'The archive is unavailable. Try again in a moment.')
        return True
    matches = find_records(items, query)
    rows = []
    if not matches:
        fr = 'Aucun résultat. Essayez le nom de famille ou un numéro complet.'
        en = 'No results. Try a last name or full reference number.'
    else:
        shown = matches[:RESULT_LIMIT]
        total = len(matches)
        fr = f'🔎 Résultats · {total}'
        en = f'🔎 Results · {total}'
        if total > RESULT_LIMIT:
            fr += f'\n{RESULT_LIMIT} premiers résultats. Précisez la recherche pour affiner.'
            en += f'\nShowing {RESULT_LIMIT} results. Enter a more specific search to narrow them.'
        icons = {'project': '📁', 'offer': '📄', 'invoice': '🧾'}
        for item in shown:
            label = f"{icons[item['kind']]} {item['reference']}"
            if item.get('client'):
                label += f" · {item['client']}"
            detail = item.get('name', '')[:120]
            if item['kind'] == 'offer' and item.get('status'):
                detail += f" · {item['status']}"
            fr += f'\n\n{label}\n{detail}'
            en += f'\n\n{label}\n{detail}'
            if str(item.get('url') or '').startswith('https://'):
                rows.append([{'text': label[:72], 'url': item['url']}])
    if unavailable:
        fr += '\n\nUne partie des archives est momentanément indisponible.'
        en += '\n\nSome archive folders are temporarily unavailable.'
    send(fr, en, rows)
    return True
