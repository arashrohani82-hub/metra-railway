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



def test_project_search_uses_client_or_number_and_preserves_draft():
    import project_search_runtime as search

    user_id = 987654326
    uid = str(user_id)
    draft = {"waiting_field": "special_note", "department": "CIV"}
    item = {
        "name": "P26-059-PHH-Agrandissement",
        "client_name": "Émilie Roy",
        "webUrl": "https://metrastructure-my.sharepoint.com/example",
    }

    def message(text):
        return {"message": {"from": {"id": user_id}, "chat": {"id": user_id}, "text": text}}

    with patch.object(app, "ALLOWED_USERS", {user_id}), \
         patch.dict(app.user_data, {uid: draft.copy()}), \
         patch.object(app, "tg", return_value=True) as tg, \
         patch.object(search, "load_projects", return_value=([item], False)):
        runtime.department_dispatch(message(search.BUTTON))
        assert app.main_menu()["keyboard"][0] == [{"text": search.BUTTON}]
        runtime.department_dispatch(message("emilie"))
        assert tg.call_args.args[2][0][0]["url"] == item["webUrl"]
        runtime.department_dispatch(message("/rechercher p26 059"))
        assert "P26-059-PHH" in tg.call_args.args[1]
        assert app.user_data[uid] == draft


def test_project_search_checks_older_years_and_keeps_available_results():
    import project_search_runtime as search

    folder = {"name": "P25-001-ABC-Structure", "folder": {}}

    def children(token, sender, path):
        if path == search.ROOT:
            return [{"name": "2026", "folder": {}}, {"name": "2025", "folder": {}}]
        if path.endswith("2026"):
            raise RuntimeError("unavailable")
        return [folder.copy()]

    with patch.object(app, "microsoft_email_config", return_value={"EMAIL_SENDER": "bot@example.com"}), \
         patch.object(app, "graph_access_token", return_value="token"), \
         patch.object(app, "list_onedrive_children", side_effect=children), \
         patch.object(ods_runtime, "_invoice_clients_for_all_projects", side_effect=lambda items: items):
        items, unavailable = search.load_projects()
    assert unavailable
    assert search.find_projects(items, "001")[0]["name"] == folder["name"]
