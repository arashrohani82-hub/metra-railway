"""Search the existing OneDrive project folders and registered client names."""

import re
import threading
import unicodedata

import ods_runtime as projects
import proposal_language

legacy = projects.legacy
BUTTON = '🔎 Rechercher un projet'
EN_BUTTON = '🔎 Search projects'
ROOT = 'Metra Structure Inc/Projects'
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


def find_projects(items, query):
    needle = search_key(query)
    if not needle:
        return []

    def rank(item):
        folder = item['name']
        client = search_key(item.get('client_name'))
        number = projects._project_number(folder)
        number_and_code = '-'.join(re.split(r'[-_]', folder, maxsplit=3)[:3])
        identifiers = {search_key(number), search_key(number_and_code)}
        if number:
            identifiers.add(search_key(number.split('-', 1)[1]))
        if needle in identifiers:
            return 0
        if needle == client:
            return 1
        if needle in client:
            return 2
        if needle in search_key(folder):
            return 3
        return 4

    # OneDrive folders arrive in descending project order.
    matches = [(rank(item), item) for item in items]
    matches.sort(key=lambda entry: entry[0])
    return [item for score, item in matches if score < 4]


def load_projects():
    config = legacy.microsoft_email_config()
    token = legacy.graph_access_token()
    sender = config['EMAIL_SENDER']
    years = legacy.list_onedrive_children(token, sender, ROOT)
    items = []
    unavailable = False
    for year in years:
        name = year.get('name') or ''
        if year.get('folder') is None or not re.fullmatch(r'20[0-9]{2}', name):
            continue
        try:
            children = legacy.list_onedrive_children(token, sender, f'{ROOT}/{name}')
        except Exception:
            legacy.logger.exception('Project search could not read a year folder')
            unavailable = True
            continue
        items.extend(item for item in children if item.get('folder') is not None
                     and projects._project_number(item.get('name')))
    items.sort(key=lambda item: item['name'], reverse=True)
    items = projects._invoice_clients_for_all_projects(items) if items else []
    for item in items:
        item['client_name'] = projects.confirmed_project_client(item['name']) or item.get('client_name')
    return items, unavailable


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
        # The strings are already localized. Keep stored client names and URLs intact.
        token = proposal_language.LANGUAGE.set('fr')
        try:
            return legacy.tg(chat_id, en if english else fr, buttons)
        finally:
            proposal_language.LANGUAGE.reset(token)

    text = str(message.get('text') or '').strip()
    command, _, argument = text.partition(' ')
    if text in (BUTTON, EN_BUTTON) or command in ('/rechercher', '/search'):
        if text in (BUTTON, EN_BUTTON):
            argument = ''
        with _lock:
            _pending.discard(chat_id)
            if not search_key(argument):
                _pending.add(chat_id)
        if not search_key(argument):
            if not send('🔎 Entrez le nom du client ou le numéro de projet. Ex. P26-059 ou 059.',
                        '🔎 Enter the client name or project number. E.g. P26-059 or 059.'):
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
        send('Entrez au moins deux caractères. Touchez 🔎 Rechercher un projet pour réessayer.',
             'Enter at least two characters. Tap 🔎 Search projects to try again.')
        return True
    try:
        items, unavailable = load_projects()
    except Exception:
        legacy.logger.exception('Project search failed')
        send('OneDrive est indisponible. Réessayez dans un instant.',
             'OneDrive is unavailable. Try again in a moment.')
        return True

    rows = []
    matches = find_projects(items, query)
    if not matches:
        fr = 'Aucun projet trouvé. Essayez le nom de famille ou le numéro complet du projet.'
        en = 'No projects found. Try the last name or full project number.'
    else:
        shown = matches[:RESULT_LIMIT]
        total = len(matches)
        fr = f'🔎 Projets trouvés · {total}'
        en = f'🔎 Projects found · {total}'
        if total > RESULT_LIMIT:
            fr += f'\n{RESULT_LIMIT} résultats affichés. Précisez le nom ou le numéro pour affiner.'
            en += f'\nShowing {RESULT_LIMIT} results. Enter a more specific name or number to narrow the search.'
        details = []
        for item in shown:
            folder = item['name']
            reference = '-'.join(re.split(r'[-_]', folder, maxsplit=3)[:3])
            label = f"{reference} · {item['client_name']}" if item.get('client_name') else folder
            details.append(f'{label[:100]}\n{folder[:160]}' if label != folder else folder[:160])
            if (item.get('webUrl') or '').startswith('https://'):
                rows.append([{'text': label[:72], 'url': item['webUrl']}])
        summary = '\n\n' + '\n\n'.join(details)
        fr += summary
        en += summary
    if unavailable:
        fr += '\n\nCertains dossiers annuels sont temporairement indisponibles.'
        en += '\n\nSome year folders are temporarily unavailable.'
    send(fr, en, rows)
    return True
