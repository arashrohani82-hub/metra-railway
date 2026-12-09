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

