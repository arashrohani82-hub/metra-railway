"""Standalone invoice flow at the deployed Telegram entry point."""
import io
import os
import tempfile
from datetime import date
from unittest.mock import patch

from pypdf import PdfReader

os.environ.setdefault('ANTHROPIC_API_KEY', 'test-key')
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='metra-extra-invoice-tests-'))

import app
import invoice_control_runtime as control
import invoice_engine
import runtime
import standalone_invoice_runtime as extra


UID = 987654901
FOLDER = 'P26-901-TST-Synthetic'
DATE = date(2026, 9, 24)
CONTACT = {'name': 'Example Customer', 'addr': '12 Example Road',
           'phone': '514-555-0123', 'email': 'client@example.test'}


def _pdf_text(buffer):
    return '\n'.join(page.extract_text() for page in PdfReader(buffer).pages)


def _telegram(client, *, action=None, text=None, kind='private'):
    person = {'id': UID}
    chat = {'id': UID, 'type': kind}
    value = ({'callback_query': {'id': 'test-id', 'data': action, 'from': person, 'message': {'chat': chat}}}
             if action else {'message': {'text': text, 'from': person, 'chat': chat}})
    assert client.post('/webhook/telegram', json=value).status_code == 200


def _tap(tg_mock, action):
    buttons = tg_mock.call_args.args[2]
    return next(c['callback_data'] for row in buttons for c in row
                if c['callback_data'].startswith(extra.PREFIX + action + ':'))


def test_private_telegram_preview_and_internal_archive_are_separate(monkeypatch, tmp_path):
    monkeypatch.setattr(app, 'ALLOWED_USERS', {UID})
    monkeypatch.setattr(app, 'WEBHOOK_SECRET', '')
    monkeypatch.setattr(app, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(app, 'INVOICE_FOLDER', 'Financial/Facture/2026')
    monkeypatch.setattr(extra, 'SESSIONS', {})
    sample_archive = [{'name': 'FAC26-023_P26-891-TST.pdf'}]
    project_items = [{'name': FOLDER, 'folder': {}}, {'name': 'P26-902-TST-Unrelated', 'folder': {}}]
    with patch.object(app.executor, 'submit', side_effect=lambda fn, *args: fn(*args)), \
         patch.object(app, 'tg') as tg, patch.object(app, 'tg_doc') as doc, \
         patch.object(extra, '_ack'), patch.object(extra, '_today', return_value=DATE), \
         patch.object(app, 'microsoft_email_config', return_value={'EMAIL_SENDER': 'sender@example.test'}), \
         patch.object(app, 'graph_access_token', return_value='test-token'), \
         patch.object(app, 'list_onedrive_children', return_value=project_items), \
         patch.object(extra.ods_runtime, '_find_history_by_project_folder', return_value=('', {})), \
         patch.object(extra.ods_runtime, 'recover_project_metadata_from_onedrive', return_value=CONTACT), \
         patch.object(extra.preview, 'financial_invoice_items', return_value=sample_archive) as list_invoices, \
         patch.object(app, 'upload_onedrive_path') as upload, patch.object(app, 'send_invoice_email') as send:
        client = runtime.app.test_client()
        _telegram(client, action=extra.PREFIX + 'start', kind='group')
        assert 'conversation privée' in tg.call_args.args[1]
        _telegram(client, action=extra.PREFIX + 'start')
        _telegram(client, text='P26-901-TST')
        _telegram(client, action=_tap(tg, 'visit'))
        _telegram(client, action=_tap(tg, 'today'))
        _telegram(client, text='600')
        approve = _tap(tg, 'approve')
        content = _pdf_text(doc.call_args.args[1])
        assert 'NON ÉMIS' in ' '.join(content.split())
        assert 'Non attribué' in content
        assert 'Visite de chantier du 2026-09-24' in content
        assert '689.85' in content
        assert 'sans envoi' in tg.call_args.args[2][0][0]['text']
        list_invoices.assert_not_called()
        upload.assert_not_called()
        send.assert_not_called()
        assert not (tmp_path / 'standalone_invoice_approvals.sqlite3').exists()

        _telegram(client, action=approve)
        paths = [call.args[2] for call in upload.call_args_list]
        assert paths == [
            'Financial/Facture/2026/FAC26-024_P26-901-TST.pdf',
            f'Metra Structure Inc/Projects/2026/{FOLDER}/Correspondence/FAC26-024_P26-901-TST.pdf',
        ]
        final_text = _pdf_text(io.BytesIO(upload.call_args_list[0].args[3]))
        assert 'Non attribué' not in final_text
        assert '024' in final_text
        assert '689.85' in final_text
        assert invoice_engine.is_extra_service_invoice(final_text)
        assert doc.call_args.args[2] == 'FAC26-024_P26-901-TST.pdf'
        _telegram(client, action=approve)
        assert upload.call_count == 2
        list_invoices.assert_called_once_with(strict=True)
        send.assert_not_called()


def test_ambiguous_upload_is_not_retried_or_renumbered(monkeypatch, tmp_path):
    monkeypatch.setattr(app, 'DATA_DIR', str(tmp_path))
    state = {'key': 'approval-1', 'amount': '600', 'step': 'preview',
             'data': {**CONTACT, 'project_folder': FOLDER, 'price': 600,
                      'extra_service': True, 'service_lines': ['Inspection 2026-09-24']}}
    with patch.object(app, 'tg') as tg, \
         patch.object(extra, '_today', return_value=DATE), \
         patch.object(extra.preview, 'financial_invoice_items', return_value=[]) as scan, \
         patch.object(app, 'graph_access_token', return_value='token'), \
         patch.object(app, 'upload_onedrive_path', side_effect=TimeoutError) as upload, \
         patch.object(app, 'send_invoice_email') as send:
        import pytest
        with pytest.raises(TimeoutError):
            extra._approve(UID, state)
        extra._approve(UID, state)
        extra._approve(UID, {**state, 'key': 'new-preview-same-service'})
        upload.assert_called_once()
        scan.assert_called_once()
        assert 'vérifier' in tg.call_args.args[1]
        send.assert_not_called()


def test_contract_billed_total_excludes_standalone_accounting_pdf():
    base = {**CONTACT, 'project_folder': FOLDER, 'price': 600}
    mandate, _, _ = invoice_engine.generate_invoice_pdf(base, 21, fixed_amount=225)
    extra_blob, _, _ = invoice_engine.generate_invoice_pdf({**base, 'extra_service': True}, 22, fixed_amount=150)
    names = ['regular.pdf', 'extra.pdf']
    with patch.object(app, 'graph_access_token', return_value='token'), \
         patch.object(app, 'list_onedrive_children', return_value=[{'name': n} for n in names]), \
         patch.object(control, '_download_onedrive_file', side_effect=lambda *_a: (extra_blob if _a[-1].endswith('extra.pdf') else mandate)):
        billed, files = control.project_billed_total(base)
    assert billed == 225
    assert len(files) == 1
