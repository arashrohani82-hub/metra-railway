"""Collect one optional project expense immediately after choosing contract billing."""
import re
import secrets
from decimal import Decimal

TYPES = {
    'survey': 'Relevé et plan de l’existant / topographie',
    'visit': 'Visite du site',
    'extra': 'Travaux supplémentaires',
}


def handle(update, bot, continue_invoice):
    cb = update.get('callback_query') or {}
    msg = cb.get('message') or update.get('message') or {}
    actor = (cb or msg).get('from', {}).get('id')
    if actor not in bot.ALLOWED_USERS:
        return False
    uid = str(actor)
    data = bot.user_data.get(uid, {})
    chat = (msg.get('chat') or {}).get('id')
    code = cb.get('data') or ''
    text = (update.get('message') or {}).get('text', '').strip()
    if not chat:
        return False

    def ask(message, options=None):
        flow = data['initial_fee']
        flow['key'] = secrets.token_hex(5)
        bot.save_user_data()
        keyboard = [[{'text': label, 'callback_data': f"fee_flow:{flow['key']}:{choice}"}]
                    for label, choice in (options or [])]
        bot.tg(chat, message, keyboard or None)
        return True

    # Existing percentage and fixed-amount entry are captured before the old invoice handler.
    percentage = fixed = None
    if code.startswith('invoice_pct:'):
        try:
            percentage = float(code.partition(':')[2])
        except ValueError:
            return False
    elif text and (data.get('waiting_invoice_percentage') or data.get('waiting_invoice_amount')):
        try:
            candidate = float(text.strip().replace(',', '.'))
        except ValueError:
            return False
        if data.get('waiting_invoice_percentage'):
            percentage = candidate
        else:
            fixed = candidate
    if percentage is not None or fixed is not None:
        if not data.get('project_folder') or data.get('invoice_issued_at'):
            return False
        if percentage is not None and not 0 < percentage <= 100:
            bot.tg(chat, 'Entrez un pourcentage entre 0 et 100.')
            return True
        if fixed is not None and fixed <= 0:
            bot.tg(chat, 'Entrez un montant supérieur à zéro.')
            return True
        data['waiting_invoice_percentage'] = False
        data['waiting_invoice_amount'] = False
        data['pending_invoice'] = None
        data.pop('fee_key', None)
        data.pop('fee_base', None)
        data.pop('fee_edit', None)
        data['initial_fee'] = dict(project=data['project_folder'], percentage=percentage,
                                   fixed_amount=fixed, step='yes_no')
        data['invoice_fees'] = []
        return ask('Y a-t-il des frais supplémentaires hors contrat à ajouter à cette facture ?',
                   [('Oui', 'yes'), ('Non', 'no')])

    flow = data.get('initial_fee')
    if not flow:
        return False
    if code in ('invoice_cancel', 'invoice_start') or text.startswith('/') or text in ('❌ Annuler', '🧾 Facturation', '🧾 Facturer un projet'):
        data.pop('initial_fee', None)
        bot.save_user_data()
        return False
    if flow['project'] != data.get('project_folder'):
        data.pop('initial_fee', None)
        bot.save_user_data()
        return False

    def finish():
        data.pop('initial_fee', None)
        bot.save_user_data()
        continue_invoice(chat, uid, percentage=flow['percentage'], fixed_amount=flow['fixed_amount'])
        return True

    if code.startswith('fee_flow:'):
        parts = code.split(':')
        if len(parts) != 3 or parts[1] != flow['key']:
            bot.tg(chat, 'Utilisez la dernière question affichée.')
            return True
        action = parts[2]
        if flow['step'] == 'yes_no':
            if action == 'no':
                return finish()
            if action == 'yes':
                flow['step'] = 'category'
                return ask('Quel type de frais ?', [
                    ('📐 Relevé, plan existant et topographie', 'survey'),
                    ('🚗 Visite du site', 'visit'),
                    ('🛠 Travaux supplémentaires', 'extra'),
                    ('✏️ Autre description', 'custom')])
        elif flow['step'] == 'category':
            if action == 'custom':
                flow['step'] = 'description'
                return ask('Écrivez la description des frais à afficher sur la facture.')
            if action in TYPES:
                flow['description'] = TYPES[action]
                flow['step'] = 'amount'
                return ask(f"{flow['description']}\nQuel est le montant avant taxes ?")
        return True
    if flow['step'] == 'description' and text:
        if len(text) > 500 or '|' in text or re.search(r'service\s+hors\s+mandat|sous[- ]?total\s*:', text, re.I):
            return ask('Description invalide. Écrivez une description de 500 caractères au plus.')
        flow['description'] = ' '.join(text.split())
        flow['step'] = 'amount'
        return ask('Quel est le montant avant taxes ?')
    if flow['step'] == 'amount' and text:
        amount = text.replace(' ', '').replace(',', '.')
        if not re.fullmatch(r'[0-9]{1,7}(?:\.[0-9]{1,2})?', amount) or Decimal(amount) <= 0:
            return ask('Montant invalide. Exemple : 1000')
        description = flow['description']
        data.setdefault('invoice_fees', []).append(dict(title=description[:80],
            description=description, amount=amount, taxable=True))
        return finish()
    return False
