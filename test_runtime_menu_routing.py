"""Regression coverage for the deployed ODS webhook's menu and old buttons."""

import os
import tempfile
from unittest.mock import patch

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="metra-menu-test-"))

import app
import ods_runtime
import runtime


def test_facturation_reply_opens_onedrive_project_selector_after_start():
    user_id = 987654321
    with patch.object(app, "ALLOWED_USERS", {user_id}), \
         patch.object(app, "tg"), \
         patch.object(app, "save_user_data"), \
         patch.object(ods_runtime, "show_onedrive_projects_for_invoice") as projects:
        runtime.department_dispatch({"message": {
            "from": {"id": user_id}, "chat": {"id": user_id}, "text": "/start",
        }})
        runtime.department_dispatch({"message": {
            "from": {"id": user_id}, "chat": {"id": user_id}, "text": "🧾 Facturation",
        }})
        projects.assert_called_once_with(user_id, str(user_id))


def test_old_project_button_after_start_opens_offer_list():
    user_id = 987654322
    app.user_data.pop(str(user_id), None)
    with patch.object(app, "ALLOWED_USERS", {user_id}), \
         patch.object(app.req, "post"), \
         patch.object(app, "show_pending_offers") as offers:
        runtime.department_dispatch({"callback_query": {
            "id": "old-button", "data": "project_create",
            "from": {"id": user_id}, "message": {"chat": {"id": user_id}},
        }})
        offers.assert_called_once_with(user_id, str(user_id))


def test_invoice_project_selection_reaches_onedrive_invoice_flow():
    user_id = 987654323
    with patch.object(app, "ALLOWED_USERS", {user_id}), \
         patch.object(app.req, "post"), \
         patch.object(ods_runtime, "select_onedrive_project") as select:
        runtime.department_dispatch({"callback_query": {
            "id": "invoice-project", "data": "od_invoice_project:2",
            "from": {"id": user_id}, "message": {"chat": {"id": user_id}},
        }})
        select.assert_called_once_with(user_id, str(user_id), "2")


def test_review_button_reaches_project_selector():
    import google_review_runtime
    user_id = 987654324
    with patch.object(app, 'ALLOWED_USERS', {user_id}), patch.object(google_review_runtime, 'show_projects') as projects:
        runtime.department_dispatch({'message': {'from': {'id': user_id}, 'chat': {'id': user_id}, 'text': google_review_runtime.BUTTON}})
        projects.assert_called_once_with(user_id, str(user_id))
    assert any(cell.get('text') == google_review_runtime.BUTTON for row in app.main_menu()['keyboard'] for cell in row)


def test_menu_refresh_includes_review_button():
    import google_review_runtime
    user_id = 987654325
    with patch.object(app, 'ALLOWED_USERS', {user_id}), patch.object(app, 'tg') as tg, patch.object(app, 'save_user_data'):
        runtime.department_dispatch({'message': {'from': {'id': user_id}, 'chat': {'id': user_id}, 'text': '/menu'}})
        keyboard = tg.call_args.kwargs['reply_markup']['keyboard']
        assert any(cell.get('text') == google_review_runtime.BUTTON for row in keyboard for cell in row)



def test_global_search_finds_client_offer_invoice_and_preserves_draft():
    import project_search_runtime as search

    user_id = 987654326
    uid = str(user_id)
    draft = {"waiting_field": "special_note", "department": "CIV"}
    records = [
        {"kind": "offer", "reference": "ODS26-119-CIV-QLQ", "name": "ODS26-119-CIV-QLQ - Drainage", "client": "Émilie Roy", "project": "P26-059-PHH", "path": "Metra Structure Inc/Offre de service/ODS26-119-CIV-QLQ.pdf"},
        {"kind": "project", "reference": "P26-059", "name": "P26-059-PHH-Agrandissement", "client": "Émilie Roy", "url": "https://example.com/project"},
        {"kind": "invoice", "reference": "FAC26-113", "name": "FAC26-113_P26-059-PHH.pdf", "client": "Émilie Roy", "project": "P26-059-PHH", "path": "Metra Structure Inc/Financial/Facture/2026/FAC26-113_P26-059-PHH.pdf"},
    ]

    def message(text):
        return {"message": {"from": {"id": user_id}, "chat": {"id": user_id}, "text": text}}

    def click(data):
        return {"callback_query": {"id": "search-choice", "data": data,
                                   "from": {"id": user_id}, "message": {"chat": {"id": user_id}}}}

    with patch.object(app, "ALLOWED_USERS", {user_id}), \
         patch.dict(app.user_data, {uid: draft.copy()}), \
         patch.object(app, "tg", return_value=True) as tg, \
         patch.object(app.req, "post"), \
         patch.object(app, "download_onedrive_path", return_value=b"%PDF-sample") as download, \
         patch.object(app, "graph_access_token", return_value="token"), \
         patch.object(app, "tg_doc") as document, \
         patch.object(search, "cached_records", return_value=(records, False)):
        runtime.department_dispatch(message(search.BUTTON))
        assert not any(cell.get('text') == search.BUTTON for row in app.main_menu()['keyboard'] for cell in row)
        runtime.department_dispatch(message("emilie"))
        assert len(tg.call_args.args[2]) == 3
        key = app.user_data[uid]['global_search']['key']
        runtime.department_dispatch(click(f'{search.PREFIX}{key}:open:1'))
        assert 'P26-059' in tg.call_args.args[1]
        runtime.department_dispatch(click(f'{search.PREFIX}{key}:project:1'))
        assert 'Quel type d’opération?' in tg.call_args.args[1]
        assert app.user_data[uid]['invoice_project_mode']['folder'] == records[1]['name']
        runtime.department_dispatch(message("/rechercher fac26-113"))
        key = app.user_data[uid]['global_search']['key']
        assert tg.call_args.args[2][0][0]['callback_data'] == f'{search.PREFIX}{key}:open:0'
        runtime.department_dispatch(click(f'{search.PREFIX}{key}:open:0'))
        assert tg.call_args.args[2][0][0]['callback_data'] == f'{search.PREFIX}{key}:file:0'
        runtime.department_dispatch(click(f'{search.PREFIX}{key}:file:0'))
        assert download.call_args.args[2] == records[2]['path']
        document.assert_called_once()
        runtime.department_dispatch(message("/rechercher ods26-119"))
        assert tg.call_args.args[2][0][0]['text'].startswith('📄 ODS26-119')
        assert all(app.user_data[uid][field] == value for field, value in draft.items())


def test_global_search_reads_historic_offer_and_invoice_archives():
    import io
    import openpyxl
    import project_search_runtime as search

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "data 2025"
    sheet.append(["Description", "Contact", "Status", "Project Code"])
    sheet.append(["ODS25-123-STR-ABC - Structure", "Émilie Roy", "Accept", "P25-001-ABC"])
    content = io.BytesIO()
    workbook.save(content)

    def children(token, sender, path):
        if path == search.PROJECT_ROOT:
            return [{"name": "2026", "folder": {}}, {"name": "2025", "folder": {}}]
        if path.endswith("Projects/2026"):
            raise RuntimeError("unavailable")
        if path.endswith("Projects/2025"):
            return [{"name": "P25-001-ABC-Structure", "folder": {}, "webUrl": "https://example.com/project"}]
        if path == search.OFFER_ROOT:
            return [{"name": "ODS25-123-STR-ABC.pdf", "webUrl": "https://example.com/offer"}]
        if path == search.INVOICE_ROOT:
            return [{"name": "2025", "folder": {}}]
        if path.endswith("Facture/2025"):
            return [{"name": "FAC25-007_P25-001-ABC.pdf", "webUrl": "https://example.com/invoice"}]
        return []

    with patch.object(app, "microsoft_email_config", return_value={"EMAIL_SENDER": "bot@example.com"}), \
         patch.object(app, "graph_access_token", return_value="token"), \
         patch.object(app, "download_onedrive_path", return_value=content.getvalue()), \
         patch.object(app, "list_onedrive_children", side_effect=children), \
         patch.object(ods_runtime, "_invoice_clients_for_all_projects", side_effect=lambda items: [{**item, "client_name": "Émilie Roy"} for item in items]):
        records, incomplete = search.load_records()
    assert incomplete
    assert {record['kind'] for record in search.find_records(records, "emilie")} == {"project", "offer", "invoice"}
    assert search.find_records(records, "FAC25-007")[0]["url"] == "https://example.com/invoice"


def test_search_can_convert_an_accepted_offer_without_a_project():
    import project_search_runtime as search

    user_id = 987654327
    offer = {"kind": "offer", "reference": "ODS26-125-STR-TMN", "name": "Inspection",
             "client": "Eliot Ngwa", "status": "Accept", "project": ""}
    with patch.object(app, 'ALLOWED_USERS', {user_id}), \
         patch.dict(app.user_data, {str(user_id): {}}, clear=False), \
         patch.object(app, 'tg', return_value=True) as tg, \
         patch.object(app.req, 'post'), \
         patch.object(app.executor, 'submit') as submit, \
         patch.object(search, 'cached_records', return_value=([offer], False)):
        runtime.department_dispatch({'message': {'from': {'id': user_id}, 'chat': {'id': user_id},
                                                 'text': '/rechercher ODS26-125'}})
        key = app.user_data[str(user_id)]['global_search']['key']

        def click(action):
            runtime.department_dispatch({'callback_query': {'id': 'choice',
                'data': f'{search.PREFIX}{key}:{action}:0', 'from': {'id': user_id},
                'message': {'chat': {'id': user_id}}}})

        click('open')
        assert any('Convertir en projet' in button['text'] for row in tg.call_args.args[2]
                   for button in row)
        click('convert')
        assert submit.call_args.args[1:3] == (user_id, str(user_id))
        assert submit.call_args.args[3] == {'reference': offer['reference']}


def test_offer_status_message_is_recorded_for_telegram_reply_jump():
    from unittest.mock import Mock

    ref = 'ODS26-222-STR-ABC'
    chat_id = 987654328
    with patch.dict(app.offers_history, {str(chat_id): {ref: {'data': {'odsNum': ref}}}}), \
         patch.object(app.req, 'post', return_value=Mock(status_code=200,
                                                         json=lambda: {'result': {'message_id': 901}})), \
         patch.object(app, 'save_offers_history'):
        buttons = [[{'text': 'Convertir', 'callback_data': f'offer_pick:{ref}'}],
                   [{'text': 'Hold', 'callback_data': 'ods_status:Hold'}]]
        assert app.tg(chat_id, 'Mettre à jour le statut', buttons)
        record = app.offers_history[str(chat_id)][ref]
        assert (record['origin_chat_id'], record['origin_message_id']) == (chat_id, 901)


def test_search_result_quotes_original_status_message_when_available():
    from unittest.mock import Mock
    import project_search_runtime as search

    ref = 'ODS26-222-STR-ABC'
    chat_id = 987654329
    uid = str(chat_id)
    item = {'kind': 'offer', 'reference': ref, 'name': ref, 'client': 'Client',
            'project': '', 'status': 'In process'}
    selection = {'key': 'abcd1234', 'query': ref, 'total': 1,
                 'matches': [item], 'incomplete': False}
    history = {ref: {'origin_chat_id': chat_id, 'origin_message_id': 901}}
    with patch.object(app, 'ALLOWED_USERS', {chat_id}), \
         patch.dict(app.user_data, {uid: {'global_search': selection}}), \
         patch.dict(app.offers_history, {uid: history}), \
         patch.object(app.req, 'post', return_value=Mock(status_code=200)) as post:
        search.handle({'callback_query': {'id': 'callback', 'from': {'id': chat_id},
                      'message': {'chat': {'id': chat_id}},
                      'data': f'{search.PREFIX}abcd1234:open:0'}})
    sent = [call.kwargs['json'] for call in post.call_args_list if '/sendMessage' in call.args[0]]
    assert sent[0]['reply_parameters']['message_id'] == 901
    assert any('convert:0' in button['callback_data'] for row in sent[0]['reply_markup']['inline_keyboard']
               for button in row)


def test_inline_search_opens_results_without_a_prompt():
    import project_search_runtime as search
    from unittest.mock import Mock

    user_id = 987654330
    offer = {'kind': 'offer', 'reference': 'ODS26-125-STR-TMN', 'name': 'Inspection',
             'client': 'Eliot Ngwa', 'project': '', 'status': 'Accept'}
    with patch.object(app, 'ALLOWED_USERS', {user_id}), \
         patch.dict(app.user_data, {str(user_id): {}}), \
         patch.object(search, 'cached_records', return_value=([offer], False)), \
         patch.object(app.req, 'post', return_value=Mock(status_code=200, json=lambda: {'ok': True})) as post, \
         patch.object(app.executor, 'submit') as submit:
        runtime.department_dispatch({'inline_query': {'id': 'query-id', 'from': {'id': user_id},
                                                       'query': 'Eliot', 'chat_type': 'private'}})
        payload = post.call_args.kwargs['json']
        assert payload['inline_query_id'] == 'query-id'
        assert len(payload['results']) == 1
        assert search.handle({'message': {'from': {'id': user_id}, 'chat': {'id': user_id},
                              'text': payload['results'][0]['input_message_content']['message_text']}})
        button = payload['results'][0]['reply_markup']['inline_keyboard'][0][0]
        assert 'convert' in button['callback_data']
        runtime.department_dispatch({'callback_query': {
            'id': 'choice', 'from': {'id': user_id}, 'inline_message_id': 'inline-message',
            'data': button['callback_data'],
        }})
        assert submit.call_args.args[3] == {'reference': offer['reference']}


def test_search_shortcut_pins_once():
    import project_search_runtime as search
    from unittest.mock import Mock

    chat_id = 987654331
    with tempfile.TemporaryDirectory() as directory, \
         patch.object(app, 'DATA_DIR', directory), \
         patch.object(app, 'ALLOWED_USERS', {chat_id}), \
         patch.object(search, '_inline_ready', True), \
         patch.object(app.req, 'post', side_effect=[
             Mock(json=lambda: {'ok': True, 'result': {'message_id': 501}}),
             Mock(json=lambda: {'ok': True}),
         ]) as post:
        search.ensure_pinned_search(chat_id)
        search.ensure_pinned_search(chat_id)
        assert post.call_count == 2
        assert post.call_args_list[0].kwargs['json']['reply_markup']['inline_keyboard'][0][0][
            'switch_inline_query_current_chat'] == ''


def test_inline_setup_subscribes_existing_webhook_to_queries():
    import project_search_runtime as search
    from unittest.mock import Mock

    previous = {'ok': True, 'result': {'url': 'https://example.com/webhook/telegram',
                                      'allowed_updates': ['message', 'callback_query']}}
    current = {'ok': True, 'result': {'url': previous['result']['url'],
                                     'allowed_updates': ['message', 'callback_query', 'inline_query']}}
    with patch.object(app, 'BOT_TOKEN', 'test-token'), \
         patch.object(app, 'WEBHOOK_SECRET', 'test-secret'), \
         patch.object(app, 'ALLOWED_USERS', set()), \
         patch.object(app.req, 'get', side_effect=[Mock(json=lambda: previous),
                                                   Mock(json=lambda: current)]), \
         patch.object(app.req, 'post', return_value=Mock(json=lambda: {'ok': True})) as post, \
         patch.object(search, 'cached_records'):
        search._configure_inline()
    webhook_calls = [call.kwargs['json'] for call in post.call_args_list
                     if call.args[0].endswith('/setWebhook')]
    assert webhook_calls == [{'url': previous['result']['url'],
                              'allowed_updates': ['message', 'callback_query', 'inline_query'],
                              'drop_pending_updates': False, 'secret_token': 'test-secret'}]
