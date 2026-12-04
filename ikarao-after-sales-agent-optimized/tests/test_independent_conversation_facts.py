"""Current mail facts must not be populated from unrelated customer/ERP history."""
import tempfile
import unittest
from pathlib import Path

from app.customer_inquiry import ensure, product_summary
from app.customer_profiles import ingest_enriched, manual_save
from app.workbench_features import FeatureStore


class IndependentConversationFacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = FeatureStore(Path(self.tmp.name) / 'features.db', 'support@example.com')

    def tearDown(self):
        self.tmp.cleanup()

    def view(self, *bodies):
        return {'thread_id': 'current', 'turns': [
            {'id': 'm' + str(n), 'role': 'customer', 'sender': 'buyer@example.com', 'body': body}
            for n, body in enumerate(bodies)]}

    def summarize(self, view, profile=None):
        inquiry = ensure(self.s, view, 'buyer@example.com')
        return product_summary(view, 'buyer@example.com', inquiry,
                               profile or self.s.customer('buyer@example.com'), self.s.mailbox)[0]

    def test_old_thread_and_erp_only_fields_do_not_populate_current_presales(self):
        old = {'fields': {'phone': '+1 555 111 2222', 'serial_number': 'OLD-ERP-SN'},
               'sources': {'phone': {'method': 'customer_mail', 'thread_id': 'old-thread'},
                           'serial_number': {'method': 'lingxing_readonly', 'thread_id': 'old-thread'}},
               'purchases': [], 'locked_fields': []}
        summary = self.summarize(self.view('Before buying, compare Break X2 and Shell S3.'), old)
        for key in ('phone', 'serial_number', 'order_number', 'channel'):
            self.assertFalse(summary.get(key), key + ' came from unrelated old customer/ERP data')

    def test_repeated_same_model_question_retains_prior_customer_order_and_sn(self):
        view = self.view('My Shell S1, order IKA12345, SN: UNITAAA001 needs help. Purchased on Amazon.',
                         'The Shell S1 still will not charge. What should I try next?')
        summary = self.summarize(view)
        self.assertEqual(summary.get('serial_number'), 'UNITAAA001')
        self.assertEqual(summary.get('order_number'), 'IKA12345')
        self.assertEqual(summary.get('channel'), 'Amazon')

    def test_new_different_model_question_does_not_carry_old_device_identifiers(self):
        view = self.view('My Shell S1, order IKA12345, SN: UNITAAA001 needs help.',
                         'A new question: I am considering Break X2. How large is the screen?')
        summary = self.summarize(view)
        self.assertFalse(summary.get('serial_number'))
        self.assertFalse(summary.get('order_number'))

    def test_failed_or_unconfirmed_ocr_is_not_a_customer_provided_core_field(self):
        view = self.view('My Shell S1 will not charge.')
        view['attachment_readings'] = [{'message_id': 'm0', 'filename': 'unclear.png', 'engine': 'tesseract',
                                       'status': 'read', 'confidence': None, 'confirmed': False,
                                       'text': 'SN: UNCERTAIN001\nOrder IKA99999'}]
        ingest_enriched(view, s=self.s)
        summary = self.summarize(view)
        self.assertFalse(summary.get('serial_number'))
        self.assertFalse(summary.get('order_number'))

    def test_complete_native_pdf_reading_can_supply_current_customer_identifiers(self):
        view = self.view('My Shell S1 will not charge. The receipt is attached.')
        view['attachment_readings'] = [{'message_id': 'm0', 'filename': 'synthetic-receipt.pdf',
                                       'engine': 'pdf-text', 'kind': 'pdf', 'status': 'read',
                                       'pages': 1, 'pages_read': 1,
                                       'text': 'Product: Shell S1\nOrder IKA12345\nSN: NATIVEPDF001'}]
        ingest_enriched(view, s=self.s)
        summary = self.summarize(view)
        self.assertEqual(summary.get('serial_number'), 'NATIVEPDF001')
        self.assertEqual(summary.get('order_number'), 'IKA12345')

    def test_explicit_same_value_correction_in_new_thread_updates_its_manual_source(self):
        old = {'thread_id': 'old', 'turns': [
            {'id': 'old1', 'role': 'customer', 'sender': 'buyer@example.com', 'body': 'My Shell S1 needs help.'}]}
        ensure(self.s, old, 'buyer@example.com')
        manual_save(self.s, 'buyer@example.com', {'serial_number': 'REUSEDMANUAL001'}, [], 0, 'review', 'old')
        current = self.view('My Shell S3 needs help. SN: CUSTOMERNEW001')
        inquiry = ensure(self.s, current, 'buyer@example.com')
        p = self.s.customer('buyer@example.com')
        manual_save(self.s, 'buyer@example.com', {'serial_number': 'REUSEDMANUAL001'}, [],
                    p['revision'], 'review', 'current', inquiry_revision=inquiry['revision'])
        saved = self.s.customer('buyer@example.com')
        self.assertEqual(saved['sources']['serial_number']['thread_id'], 'current')
        self.assertEqual(self.summarize(current, saved).get('serial_number'), 'REUSEDMANUAL001')
