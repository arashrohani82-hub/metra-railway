import io
import unittest
from types import SimpleNamespace
from pypdf import PdfReader
import invoice_fees
from invoice_engine import generate_invoice_pdf


class InvoiceFeeTest(unittest.TestCase):
    def test_edit_and_pdf(self):
        d = dict(project_folder='P26-123', price=3500)
        user = dict(id=1)
        msg = {'from': user, 'chat': user}
        base = dict(project_folder=d['project_folder'], percentage=75, fixed_amount=None)
        bot = SimpleNamespace(ALLOWED_USERS=[1], user_data={'1': d},
                              tg=lambda *args: None, save_user_data=lambda: None)

        def preview(chat, uid, **kwargs):
            d.update(fee_base=base, pending_invoice=base)
            invoice_fees.buttons(d)

        def action(name):
            code = 'fees:' + d['fee_key'] + ':' + name
            return dict(callback_query={'message': msg, 'from': user, 'data': code})

        def run(update):
            self.assertTrue(invoice_fees.handle(update, bot, preview))

        preview(1, '1')
        stale = action('send')
        for command, title, amount, tax in [('add', 'Relevé', '999', 'tax'),
                                            ('edit0', '=', '1000,00', 'tax'),
                                            ('add', 'Autre', '75', 'none')]:
            run(action(command))
            self.assertIsNone(d['pending_invoice'])
            for text in (title, 'Drainage & nivellement', amount):
                run(dict(message=dict(msg, text=text)))
            run(action(tax))
        run(stale)
        self.assertEqual(generate_invoice_pdf(d, 1, 75)[1]['total'], 4242.84)
        run(action('del1'))
        pdf, v, _ = generate_invoice_pdf(d, 1, fixed_amount=2625)
        reader = PdfReader(io.BytesIO(pdf))
        self.assertIn('Drainage & nivellement', reader.pages[0].extract_text())
        self.assertEqual(reader.metadata.subject, 'Metra contract HT=2625.00')
        self.assertEqual(v['total'], 4167.84)
        run(action('del0'))
        self.assertEqual(generate_invoice_pdf(d, 1, 75)[1]['subtotal'], 2625)
