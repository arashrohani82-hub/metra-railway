"""Edit approved fees on a project invoice before issuing it."""
import re
import secrets
import threading
from collections import defaultdict
from decimal import Decimal


def buttons(data):
    key = data['fee_key'] = secrets.token_hex(6)
    def button(text, action):
        return dict(text=text, callback_data=f'fees:{key}:{action}')
    rows = [[button('➕ Ajouter des frais supplémentaires', 'add')]]
    for i, fee in enumerate(data.get('invoice_fees', [])):
        rows.append([button(f"✏️ {i+1}. {fee['title'][:28]}", f'edit{i}'),
                     button('🗑 Supprimer', f'del{i}')])
    rows.append([button('✅ Confirmer et envoyer', 'send')])
    return rows


_locks = defaultdict(threading.RLock)


def handle(update, bot, preview):
    source = update.get('callback_query') or update.get('message') or {}
    actor = (source.get('from') or {}).get('id')
    if actor not in bot.ALLOWED_USERS:
        return False
    with _locks[actor]:
        return _handle(update, bot, preview)


def _handle(update, bot, preview):
    cb = update.get('callback_query') or {}
    msg = cb.get('message') or update.get('message') or {}
    actor = ((cb or msg).get('from') or {}).get('id')
    uid = str(actor)
    d = bot.user_data.get(uid, {})
    chat = (msg.get('chat') or {}).get('id')
    code = cb.get('data', '')
    text = '' if cb else (msg.get('text') or '').strip()
    draft = d.get('fee_edit')
    if actor not in bot.ALLOWED_USERS or not chat:
        return False

    def say(prompt, choices=()):
        key = d['fee_key'] = secrets.token_hex(6)
        bot.save_user_data()
        rows = [[dict(text=label, callback_data=f'fees:{key}:{action}')]
                for label, action in [*choices, ('↩️ Retour à l’aperçu', 'back')]]
        bot.tg(chat, prompt, rows)
        return True

    if not code.startswith('fees:'):
        if code == 'invoice_confirm' and (d.get('fee_key') or d.get('invoice_fees')):
            bot.tg(chat, 'Utilisez le dernier aperçu PDF.')
            return True
        if code == 'invoice_cancel':
            for field in ('fee_edit', 'fee_key', 'invoice_fees', 'fee_base'):
                d.pop(field, None)
        if not draft:
            return False
        if cb or text.startswith(('/', '❌', '🧾', '📬', '📊', '📝', '📁', '❓')):
            d.pop('fee_edit', None)
            d.pop('fee_key', None)
            bot.save_user_data()
            return False
        if not text:
            return True

    base = d.get('fee_base') or {}
    action = ''
    if cb:
        if code.count(':') != 2:
            return True
        _, key, action = code.split(':', 2)
        try:
            bot.req.post(f'https://api.telegram.org/bot{bot.BOT_TOKEN}/answerCallbackQuery',
                         json={'callback_query_id': cb.get('id')}, timeout=3)
        except Exception:
            pass
        if key != d.get('fee_key'):
            bot.tg(chat, 'Aperçu périmé. Utilisez le dernier message.')
            return True
    if not base or base['project_folder'] != d.get('project_folder') or d.get('invoice_issued_at'):
        bot.tg(chat, 'Rouvrez la facturation du projet.')
        return True
    if action == 'send':
        if d.get('pending_invoice') and not draft:
            bot.do_issue_invoice(chat, uid)
        return True

    items = d.setdefault('invoice_fees', [])
    d['pending_invoice'] = None
    if action == 'add' or action.startswith('edit'):
        i = len(items) if action == 'add' else int(action[4:])
        d['fee_edit'] = dict(index=i, step='title')
        return say('Type de frais (ex. Relevé topographique)' +
                   (' (= pour conserver)\nActuel — ' + items[i]['title'] if i < len(items) else ''))
    if action.startswith('del'):
        items.pop(int(action[3:]))
    elif action != 'back':
        if not draft:
            return True
        step = draft['step']
        i = draft['index']
        old = items[i] if i < len(items) else {}
        if step in ('title', 'description'):
            if text == '=' and old:
                text = old[step]
            limit = 80 if step == 'title' else 500
            if not text or len(text) > limit or re.search(r'service\s+hors\s+mandat|sous[- ]?total\s*:', text, re.I):
                return say(f'Texte invalide ou libellé réservé. Maximum {limit} caractères.')
            draft[step] = ' '.join(text.split())
            if step == 'title':
                draft['step'] = 'description'
                return say('Description à imprimer sur la facture' +
                           (' (= pour conserver)\n' + old['description'] if old else ''))
            draft['step'] = 'amount'
            return say('Montant convenu avant taxes (ex. 1000,00)' +
                       ('\nActuel — ' + old['amount'] if old else ''))
        if step == 'amount':
            amount = text.replace(',', '.')
            if not re.fullmatch(r'[0-9]{1,7}(?:[.][0-9]{1,2})?', amount) or Decimal(amount) <= 0:
                return say('Entrez un montant positif, par exemple 1000,00.')
            draft.update(amount=amount, step='tax')
            return say('Taxes applicables aux frais ?', [('TPS + TVQ', 'tax'), ('Sans taxes', 'none')])
        if action not in ('tax', 'none'):
            return say('Choisissez les taxes.', [('TPS + TVQ', 'tax'), ('Sans taxes', 'none')])
        fee = {k: draft[k] for k in ('title', 'description', 'amount')}
        fee['taxable'] = action == 'tax'
        items[i:i+1] = [fee]
    d.pop('fee_edit', None)
    d.pop('fee_key', None)
    bot.save_user_data()
    preview(chat, uid, percentage=base['percentage'], fixed_amount=base['fixed_amount'])
    return True
