import unittest
from types import SimpleNamespace
import invoice_fee_flow
from invoice_engine import generate_invoice_pdf

class FeeFlowTest(unittest.TestCase):
    def test_yes_and_no(self):
        d = {'project_folder': 'P26-123', 'price': 3500,
             'invoice_issued_at': '2026-12-01T10:00:00', 'invoice_number': 99}
        messages = []
        previews = []
        bot = SimpleNamespace(ALLOWED_USERS=[1], user_data={'1': d},
                              save_user_data=lambda: None,
                              tg=lambda *args: messages.append(args))
        msg = {'chat': {'id': 1}, 'from': {'id': 1}}
        def call(action):
            return invoice_fee_flow.handle({'callback_query': {'from': {'id': 1},
                'message': msg, 'data': action}}, bot,
                lambda *args, **kwargs: previews.append((args, kwargs)))
        def choose(action):
            return call(f"fee_flow:{d['initial_fee']['key']}:{action}")
        def say(text):
            return invoice_fee_flow.handle({'message': dict(msg, text=text)}, bot,
                lambda *args, **kwargs: previews.append((args, kwargs)))
        self.assertTrue(call('invoice_pct:75'))
        self.assertIn('hors contrat', messages[-1][1])
        self.assertTrue(choose('yes'))
        self.assertTrue(choose('survey'))
        self.assertTrue(say('1000'))
        self.assertEqual(previews[-1][1]['percentage'], 75)
        self.assertEqual(generate_invoice_pdf(d, 1, percentage=75)[1]['total'], 4167.84)
        self.assertTrue(call('invoice_pct:50'))
        self.assertTrue(choose('no'))
        self.assertEqual(d['invoice_fees'], [])
        self.assertEqual(previews[-1][1]['percentage'], 50)
        self.assertTrue(call('invoice_pct:75'))
        self.assertTrue(choose('yes'))
        self.assertTrue(choose('custom'))
        self.assertTrue(say('Travaux de drainage supplémentaires'))
        self.assertTrue(say('125,50'))
        self.assertEqual(d['invoice_fees'][0]['amount'], '125.50')

if __name__ == '__main__':
    unittest.main()
