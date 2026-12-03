"""Billing address confirmation through the deployed webhook and generated PDF."""
import os
import tempfile
from unittest.mock import patch
import io

os.environ.setdefault('ANTHROPIC_API_KEY', 'test-key')
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='metra-address-test-'))

import app
import runtime
import invoice_control_runtime as control
from invoice_engine import generate_invoice_pdf
from pypdf import PdfReader

USER = 987655555


def dispatch(text=None, callback=None):
    if callback:
        runtime.department_dispatch({'callback_query': {'id': 'address-test', 'data': callback,
            'from': {'id': USER}, 'message': {'chat': {'id': USER}}}})
    else:
        runtime.department_dispatch({'message': {'text': text, 'from': {'id': USER}, 'chat': {'id': USER}}})


def setup_data():
    data = {'name': 'Client', 'addr': '100 Project Street', 'phone': '514-555-1234',
            'email': 'client@example.com', 'project_folder': 'P26-031-AGR',
            'project_created': True, 'price': 1800}
    app.user_data[str(USER)] = data
    return data


def test_edit_requires_confirmation_and_preserves_project_address():
    data = setup_data()
    with patch.object(app, 'ALLOWED_USERS', {USER}), patch.object(app, 'tg'), \
         patch.object(app, 'save_user_data'), patch.object(app.req, 'post'), \
         patch.object(control, '_invoice_status', return_value={'contract': 1800, 'billed': 0, 'remaining': 1800}), \
         patch.object(control.preview, 'show_invoice_preview_pdf') as preview:
        control.show_invoice_preview_control(USER, str(USER), percentage=25)
        assert data['project_address'] == '100 Project Street'
        preview.assert_not_called()
        dispatch(callback='invoice_address_edit')
        dispatch(text='200 Billing Avenue\nMontreal QC H1H 1H1')
        assert data['addr'].startswith('200 Billing Avenue')
        assert data['project_address'] == '100 Project Street'
        preview.assert_not_called()
        dispatch(callback='invoice_address_ok')
        preview.assert_called_once_with(USER, str(USER), percentage=25, fixed_amount=None)
        assert control._billing_address_is_confirmed(data)


def test_default_address_can_be_confirmed_without_editing():
    data = setup_data()
    data['billing_address_preview'] = {'percentage': None, 'fixed_amount': 400}
    with patch.object(app, 'ALLOWED_USERS', {USER}), patch.object(app, 'tg'), \
         patch.object(app, 'save_user_data'), patch.object(app.req, 'post'), \
         patch.object(control, 'show_invoice_preview_control') as preview:
        control.show_billing_address(USER, str(USER))
        dispatch(callback='invoice_address_ok')
        assert data['addr'] == '100 Project Street'
        assert control._billing_address_is_confirmed(data)
        preview.assert_called_once_with(USER, str(USER), percentage=None, fixed_amount=400)


def test_old_send_button_cannot_issue_before_address_confirmation():
    setup_data()['pending_invoice'] = {'percentage': 25}
    with patch.object(app, 'tg'), patch.object(control, '_original_issue_invoice') as issue:
        control.issue_invoice_with_confirmed_address(USER, str(USER))
        issue.assert_not_called()


def test_cancel_exits_edit_without_consuming_next_message():
    data = setup_data()
    data['waiting_billing_address_input'] = True
    data['billing_address_preview'] = {'percentage': 25, 'fixed_amount': None}
    with patch.object(app, 'ALLOWED_USERS', {USER}), patch.object(app, 'save_user_data'):
        assert not control.handle_billing_address({'message': {'from': {'id': USER}, 'text': '❌ Annuler'}})
    assert not data.get('waiting_billing_address_input')
    assert not data.get('billing_address_preview')


def test_pdf_separates_billing_and_project_addresses():
    data = setup_data()
    data.update(addr='200 Billing Avenue', project_address='100 Project Street')
    pdf, _, _ = generate_invoice_pdf(data, 57, percentage=25, logo_path=None)
    text = '\n'.join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
    assert '200 Billing Avenue' in text
    assert '100 Project Street' in text
    assert text.index('200 Billing Avenue') < text.index('100 Project Street')

def _converted_register(data, accepted_price, duplicate=False):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = 'data 2026'
    ws.append(['Description', 'Status', 'Accepted Price', 'Project Code'])
    ws.append([data['odsNum'], 'Accept', accepted_price, data['project_folder']])
    if duplicate:
        ws.append([data['odsNum'], 'Accept', accepted_price, data['project_folder']])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_invoice_options_reads_fresh_price_for_existing_converted_offer():
    data = setup_data()
    data['odsNum'] = 'ODS26-990-GEO-TST'
    data['price'] = 8400
    content = _converted_register(data, 7700)
    with patch.object(app, 'tg') as tg, patch.object(app, 'save_user_data'), \
         patch.object(app, 'microsoft_email_config', return_value={'EMAIL_SENDER': 'sender@example.test'}), \
         patch.object(app, 'graph_access_token', return_value='test-token'), \
         patch.object(app, 'download_onedrive_path', return_value=content), \
         patch.object(control, 'project_billed_total', return_value=(0, [])), \
         patch.object(control, '_receipt_summary', return_value='No payments'):
        control.show_invoice_options_control(USER, str(USER))
        assert '7,700.00' in tg.call_args.args[1]
        assert data['price'] == 7700
        assert data['quoted_price'] == 8400


def test_invoice_confirmation_requires_new_preview_after_fee_change_and_unique_link():
    data = setup_data()
    data['odsNum'] = 'ODS26-990-GEO-TST'
    data['price'] = 8400
    data['invoice_po_confirmed'] = True
    data['pending_invoice'] = {'percentage': 25, 'contract_price': '8400',
                               'project_folder': data['project_folder'], 'ods_ref': data['odsNum']}
    content = _converted_register(data, 7700)
    with patch.object(app, 'tg') as tg, patch.object(app, 'save_user_data'), \
         patch.object(control, '_billing_address_is_confirmed', return_value=True), \
         patch.object(app, 'microsoft_email_config', return_value={'EMAIL_SENDER': 'sender@example.test'}), \
         patch.object(app, 'graph_access_token', return_value='test-token'), \
         patch.object(app, 'download_onedrive_path', return_value=content) as download, \
         patch.object(control, '_original_issue_invoice') as issue:
        control.issue_invoice_with_confirmed_address(USER, str(USER))
        assert 'nouvel aperçu' in tg.call_args.args[1]
        assert not data['pending_invoice']
        issue.assert_not_called()
        data['pending_invoice'] = {'percentage': 25, 'contract_price': '7700',
                                   'project_folder': data['project_folder'], 'ods_ref': data['odsNum']}
        data['price'] = 7700
        download.return_value = _converted_register(data, 7700, duplicate=True)
        control.issue_invoice_with_confirmed_address(USER, str(USER))
        assert 'vérification du prix accepté impossible' in tg.call_args.args[1]
        issue.assert_not_called()
        download.return_value = content
        control.issue_invoice_with_confirmed_address(USER, str(USER))
        issue.assert_called_once_with(USER, str(USER))
