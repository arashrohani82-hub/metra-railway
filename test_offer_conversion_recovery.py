"""Older offers visible in List.xlsx must still convert through the follow-up button."""

import os
import tempfile
from unittest.mock import patch
import io
from decimal import Decimal

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="metra-conversion-test-"))

import app
import offer_followup_runtime as followup
from openpyxl import Workbook, load_workbook
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject
from reportlab.pdfgen.canvas import Canvas
import pytest


def test_followup_recovers_archived_offer_before_confirmation():
    uid = "987654324"
    offer = {"reference": "ODS26-119-APL"}
    app.offers_history.pop(uid, None)
    def restore(user, reference):
        assert (user, reference) == (uid, offer["reference"])
        app.offers_history[uid] = {reference: {"data": {"odsNum": reference}}}
        return reference

    with patch("ods_recovery._recover_from_xlsx", side_effect=restore) as recover, \
         patch.object(app, "show_offer_conversion_confirmation") as confirm:
        followup._confirm_conversion_from_followup(int(uid), uid, offer)
    recover.assert_called_once()
    confirm.assert_called_once_with(int(uid), uid, offer["reference"])
    app.offers_history.pop(uid, None)


def test_recovered_project_copies_original_offer_files():
    data = {
        "odsNum": "ODS26-119-APL", "project_title": "Mur de soutènement",
        "recovered_from_onedrive": True,
        "recovered_archive_root": "Metra Structure Inc/Offre de service/Structure",
        "recovered_archive_file": "ODS26-119-APL-Mur-de-soutènement.xlsx",
    }
    source = data["recovered_archive_root"]
    files = {f"{source}/ODS26-119-APL-Mur-de-soutènement.{ext}": content
             for ext, content in (("xlsx", b"original-xlsx"), ("pdf", b"original-pdf"))}
    uploads = []
    with patch.object(app, "microsoft_email_config", return_value={"EMAIL_SENDER": "sender@example.com"}), \
         patch.object(app, "graph_access_token", return_value="token"), \
         patch.object(app, "create_onedrive_folder", return_value={"webUrl": "https://example.test/project"}), \
         patch.object(app, "list_onedrive_children", side_effect=[[], [{"name": "ODS26-119-APL-Mur-de-soutènement.pdf"}]]), \
         patch.object(app, "download_onedrive_path", side_effect=lambda _t, _s, path: files[path]), \
         patch.object(app, "upload_onedrive_path", side_effect=lambda _t, _s, path, content, _mime: uploads.append((path, content))), \
         patch.object(app, "generate_pdf", side_effect=AssertionError("Must copy original PDF")), \
         patch.object(app, "generate_excel", side_effect=AssertionError("Must copy original spreadsheet")):
        folder, _ = app.create_project_from_ods(data)
    assert folder.startswith("P26-")
    assert [content for _, content in uploads] == [b"original-pdf", b"original-xlsx"]


def test_final_price_force_reply_previews_exact_amount_without_creating_project(monkeypatch):
    uid = 987654324
    ref = 'ODS26-961-STR-TST'
    monkeypatch.setattr(app, 'ALLOWED_USERS', {uid})
    monkeypatch.setattr(app, 'BOT_TOKEN', '12345:test')
    monkeypatch.setitem(app.offers_history, str(uid), {ref: {'data': {'price': 7000}}})
    monkeypatch.setitem(app.user_data, str(uid), {})
    msg = {'from': {'id': uid}, 'chat': {'id': uid}, 'text': '6 500,50 $',
           'reply_to_message': {'from': {'id': 12345}, 'text': f'{app.DISCOUNT_PROMPT}PRIX {ref}\\n'}}
    def choose(action):
        return app.handle_offer_discount({'callback_query': {
            'from': {'id': uid}, 'message': {'chat': {'id': uid}}, 'data': f'{action}:{ref}'}})
    with patch.object(app, 'tg') as tg, patch.object(app.executor, 'submit') as submit, \
         patch.object(app, 'save_user_data'), patch.object(app, '_ack_offer_discount'):
        assert choose('offer_prix')
        assert app.handle_offer_discount({'message': msg})
        assert 'Rabais : 499.50 $' in tg.call_args.args[1]
        assert '6,500.50 $' in tg.call_args.args[1]
        assert tg.call_args.args[2][0][0]['callback_data'].startswith(f'offer_pok:{ref}:')
        submit.assert_not_called()
        assert choose('offer_prix')
        msg['text'] = '7500'
        assert app.handle_offer_discount({'message': msg})
        assert 'ne pas dépasser' in tg.call_args.args[1]
        submit.assert_not_called()


def test_discount_updates_project_archive_register_and_billing(monkeypatch):
    uid = '987654324'
    ref = 'ODS26-161-STR-QHH'
    data = {'odsNum': ref, 'price': 7000, 'email_sent_at': '2026-11-16'}
    folder = 'P26-060-QHH-Projet'
    monkeypatch.setitem(app.offers_history, uid, {ref: {'data': data}})
    monkeypatch.setitem(app.user_data, uid, {})
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'data 2026'
    sheet.append(list(app.ODS_LIST_HEADERS.values()))

    def create_project(offer):
        assert offer['price'] == 6500.50
        assert offer['quoted_price'] == 7000
        offer['project_folder'] = folder
        return folder, ''

    with patch.object(app, 'create_project_from_ods', side_effect=create_project) as create, \
         patch.object(app, 'sync_ods_list', side_effect=lambda *a, **kw: app.upsert_ods_list_workbook(workbook, *a, **kw)), \
         patch.object(app, 'save_user_data'), patch.object(app, 'save_offers_history'), patch.object(app, 'tg'):
        app.do_create_project(1, uid, ref, '650050')
        app.do_create_project(1, uid, ref, '600000')

    create.assert_called_once()
    values = dict(zip(next(sheet.values), list(sheet.values)[1]))
    assert values['Price($)'] == 7000
    assert values['Accepted Price'] == 6500.50
    assert app.user_data[uid]['price'] == 6500.50
    assert app.offers_history[uid][ref]['data']['quoted_price'] == 7000

def _conversion_updates(uid, ref, client):
    def dispatch(action=None, text=None):
        chat = {'id': uid}
        user = {'id': uid}
        value = ({'callback_query': {'id': 'abc', 'data': action, 'from': user, 'message': {'chat': chat}}}
                 if action else {'message': {'text': text, 'from': user, 'chat': chat}})
        response = client.post('/webhook/telegram', json=value)
        assert response.status_code == 200
    return dispatch


def test_webhook_converts_discount_to_both_correspondence_files_and_register(monkeypatch):
    import runtime
    uid = 987654120
    ref = 'ODS26-951-GEO-TST'
    base_price, final_price = 8900, 8000
    data = {'odsNum': ref, 'department': 'GEO', 'name': 'Test Client',
            'project_title': 'Test project', 'price': base_price,
            'email_sent_at': '2026-04-03'}
    monkeypatch.setattr(app, 'ALLOWED_USERS', {uid})
    monkeypatch.setattr(app, 'WEBHOOK_SECRET', '')
    monkeypatch.setitem(app.offers_history, str(uid), {ref: {'data': data}})
    monkeypatch.setitem(app.user_data, str(uid), {})
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'data 2026'
    sheet.append(list(app.ODS_LIST_HEADERS.values()))
    uploaded = {}
    fake = _conversion_updates(uid, ref, runtime.app.test_client())
    with patch.object(app, 'tg') as tg, patch.object(app, '_ack_offer_discount'), \
         patch.object(app, 'save_user_data'), patch.object(app, 'save_offers_history'), \
         patch.object(app.executor, 'submit', side_effect=lambda fn, *args: fn(*args)), \
         patch.object(app, 'microsoft_email_config', return_value={'EMAIL_SENDER': 'sender@example.test'}), \
         patch.object(app, 'graph_access_token', return_value='token'), \
         patch.object(app, 'create_onedrive_folder', return_value={'webUrl': 'https://example.test/p'}), \
         patch.object(app, 'list_onedrive_children', return_value=[]), \
         patch.object(app, 'upload_onedrive_path', side_effect=lambda _t, _s, path, blob, _mime: uploaded.update({path: blob})), \
         patch.object(app, 'sync_ods_list', side_effect=lambda *args, **kw: app.upsert_ods_list_workbook(workbook, *args, **kw)):
        fake(action=f'offer_pick:{ref}')
        options = tg.call_args.args[2]
        assert {b['callback_data'] for row in options for b in row}.issuperset(
            {f'offer_rabais:{ref}', f'offer_prix:{ref}', f'offer_same:{ref}'})
        fake(action=f'offer_rabais:{ref}')
        assert 'PAS le prix final' in tg.call_args.args[1]
        for invalid in ('0', '-5', '8900', '9000'):
            fake(text=invalid)
            assert tg.call_args.args[1].startswith('❌')
            assert not uploaded
        fake(text='900')
        message, keys = tg.call_args.args[1:3]
        assert '8,900.00 $ − 900.00 $ = 8,000.00 $' in message
        stale_accept = keys[0][0]['callback_data']
        assert len(stale_accept.encode()) <= 64
        fake(action=f'offer_same:{ref}')
        assert '0.00 $ = 8,900.00 $' in tg.call_args.args[1]
        fake(action=stale_accept)
        assert 'plus actif' in tg.call_args.args[1]
        assert not uploaded
        fake(action=f'offer_rabais:{ref}')
        fake(text='900')
        confirm = tg.call_args.args[2][0][0]['callback_data']
        fake(action=confirm)
        assert '8,000.00' in tg.call_args.args[1]
        assert len(uploaded) == 2
        fake(action=confirm)
        assert len(uploaded) == 2
    assert all('/Correspondence/' in key for key in uploaded)
    xl_bytes = next(blob for path, blob in uploaded.items() if path.endswith('.xlsx'))
    pdf_bytes = next(blob for path, blob in uploaded.items() if path.endswith('.pdf'))
    assert load_workbook(io.BytesIO(xl_bytes))['ODS']['E47'].value == final_price
    assert '8,000.00' in '\n'.join(page.extract_text() for page in PdfReader(io.BytesIO(pdf_bytes)).pages)
    assert app.user_data[str(uid)]['price'] == final_price
    assert app.offers_history[str(uid)][ref]['data']['price'] == final_price
    headers, entry = list(sheet.values)
    values = dict(zip(headers, entry))
    assert values['Price($)'] == base_price
    assert values['Accepted Price'] == final_price


def _sample_archived_bytes(signed=False):
    xl = Workbook()
    sheet = xl.active
    sheet.title = 'ODS'
    sheet['D47'], sheet['E47'], sheet['F47'], sheet['F48'] = 1, 8400, '=E47*D47', '=SUM(F47:F47)'
    sheet['B47'] = 'Original custom scope'
    xdata = io.BytesIO()
    xl.save(xdata)
    pdata = io.BytesIO()
    c = Canvas(pdata)
    c.drawString(50, 730, 'Original custom scope - CAD 8,400.00')
    c.save()
    if signed:
        writer = PdfWriter(clone_from=io.BytesIO(pdata.getvalue()))
        writer.root_object[NameObject('/DSS')] = DictionaryObject({NameObject('/V'): NumberObject(1)})
        pdata = io.BytesIO()
        writer.write(pdata)
    return pdata.getvalue(), xdata.getvalue()


def test_recovered_offer_canonical_fee_preserves_custom_scope_and_formulas():
    from offer_price_archival import revise_archived_offer
    original_pdf, original_xl = _sample_archived_bytes()
    p, x = revise_archived_offer(original_pdf, original_xl, 'ODS26-910-GEO-TST', Decimal('8400'), Decimal('7700'))
    pages = PdfReader(io.BytesIO(p)).pages
    assert len(pages) == 2
    assert 'Agreed fee before tax: CAD 7,700.00' in pages[0].extract_text()
    assert 'Original custom scope' in pages[1].extract_text()
    sheet = load_workbook(io.BytesIO(x))['ODS']
    assert sheet['E47'].value == 7700
    assert sheet['F47'].value == '=E47*D47'
    assert sheet['B47'].value == 'Original custom scope'
    assert load_workbook(io.BytesIO(original_xl))['ODS']['E47'].value == 8400


def test_recovered_signed_offer_is_not_rewritten():
    from offer_price_archival import revise_archived_offer
    p, x = _sample_archived_bytes(signed=True)
    with pytest.raises(ValueError, match='PDF original est signé'):
        revise_archived_offer(p, x, 'ODS26-910-GEO-TST', Decimal('8400'), Decimal('7700'))

def test_register_retry_never_overwrites_existing_accepted_fee():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'data 2026'
    sheet.append(list(app.ODS_LIST_HEADERS.values()) + ['Project Code'])
    ref = 'ODS26-909-GEO-TST'
    data = {'odsNum': ref, 'email_sent_at': '2026-04-03', 'price': 8300,
            'project_folder': 'P26-901-TST-Synthetic'}
    app.upsert_ods_list_workbook(workbook, {**data, 'quoted_price': 8300, 'price': 7500}, 'Accept')
    output = io.BytesIO()
    workbook.save(output)
    with patch.object(app, 'microsoft_email_config', return_value={'EMAIL_SENDER': 'sender@example.test'}), \
         patch.object(app, 'graph_access_token', return_value='test'), \
         patch.object(app, 'download_onedrive_path', return_value=output.getvalue()), \
         patch.object(app, 'upload_onedrive_path') as upload:
        assert app.sync_ods_list(data, 'Accept', preserve_acceptance=True) == 2
        upload.assert_not_called()
        with pytest.raises(ValueError, match='ne correspond pas'):
            app.sync_ods_list({**data, 'project_folder': 'P26-902-TST-Other'},
                              'Accept', preserve_acceptance=True)
        upload.assert_not_called()
