"""Independent current-consultation acceptance, isolated synthetic customers."""
import copy
import tempfile
import unittest
from pathlib import Path

from app.customer_inquiry import ensure, read
from app.customer_profiles import manual_save
from app.workbench_features import FeatureStore


class IndependentInquiry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = FeatureStore(Path(self.tmp.name) / 'features.db', 'support@example.com')

    def tearDown(self):
        self.tmp.cleanup()

    def view(self, body, thread='t1', message='m1'):
        return {'thread_id': thread, 'turns': [
            {'id': message, 'sender': 'buyer@example.com', 'role': 'customer', 'body': body}]}

    def test_two_presale_devices_are_consultation_models_without_purchase_records(self):
        value = ensure(self.s, self.view('Before buying, could you compare Break X2 and Shell S3?'), 'buyer@example.com')
        self.assertEqual(set(value['models']), {'Break X2', 'Shell S3'})
        self.assertEqual(value['status'], 'comparison')
        self.assertEqual(self.s.customer('buyer@example.com')['purchases'], [])

    def test_same_customer_different_threads_do_not_share_inquiry_devices(self):
        ensure(self.s, self.view('Is Break X2 suitable for my room?', 'one'), 'buyer@example.com')
        ensure(self.s, self.view('Can you compare Shell S2 and Shell S3?', 'two'), 'buyer@example.com')
        self.assertEqual(read(self.s, 'one', 'buyer@example.com')['models'], ['Break X2'])
        self.assertEqual(set(read(self.s, 'two', 'buyer@example.com')['models']), {'Shell S2', 'Shell S3'})
        self.assertEqual(read(self.s, 'two', 'other@example.com')['models'], [])

    def test_latest_question_wins_over_owned_device_recommendation_quote_and_signature(self):
        value = self.view('I own a Shell S1.', message='m1')
        value['subject'] = 'Old order for Break X1'
        value['turns'] += [
            {'id': 'm2', 'role': 'support', 'body': 'We recommend Shell S2.'},
            {'id': 'm3', 'role': 'customer', 'sender': 'buyer@example.com',
             'body': 'A different question: what inputs does Break X2 have?\n\n--\nShell S3 enthusiast\n\nOn Tuesday, support wrote:\nBuy Break X1.'}]
        current = ensure(self.s, value, 'buyer@example.com')
        self.assertEqual(current['models'], ['Break X2'])
        follow = copy.deepcopy(value)
        follow['turns'].append({'id': 'm4', 'sender': 'buyer@example.com', 'role': 'customer',
                                'body': 'Does it also work outdoors?'})
        self.assertEqual(ensure(self.s, follow, 'buyer@example.com')['models'], ['Break X2'])

    def test_manual_current_inquiry_is_separate_from_global_manual_product_and_changes_on_new_topic(self):
        profile = manual_save(self.s, 'buyer@example.com', {'product': 'Historical manual product'}, [], 0, 'review')
        view = self.view('Tell me about Break X2.')
        inquiry = ensure(self.s, view, 'buyer@example.com')
        saved = manual_save(self.s, 'buyer@example.com', {}, [], profile['revision'], 'review', 't1',
                            {'revision': inquiry['revision'], 'models': ['Shell S3']})
        same = ensure(self.s, view, 'buyer@example.com')
        self.assertEqual(same['models'], ['Shell S3'])
        self.assertTrue(same['manual'])
        self.assertEqual(saved['fields']['product'], 'Historical manual product')
        view['turns'].append({'id': 'm2', 'sender': 'buyer@example.com', 'role': 'customer',
                              'body': 'A new question: how does Shell S2 compare?'})
        updated = ensure(self.s, view, 'buyer@example.com')
        self.assertEqual(updated['models'], ['Shell S2'])
        self.assertTrue(any(h.get('models') == ['Shell S3'] for h in updated['history']))
        self.assertEqual(self.s.customer('buyer@example.com')['fields']['product'], 'Historical manual product')

    def test_new_unknown_device_does_not_reuse_previous_model(self):
        view = self.view('I have a question about Break X1.')
        ensure(self.s, view, 'buyer@example.com')
        view['turns'].append({'id': 'm2', 'sender': 'buyer@example.com', 'role': 'customer',
                              'body': 'New question about another device. I do not know its model.'})
        unknown = ensure(self.s, view, 'buyer@example.com')
        self.assertEqual(unknown['models'], [])
        self.assertEqual(unknown['status'], 'unknown')

    def test_model_in_a_conventional_thank_you_signature_is_not_the_question_model(self):
        view = self.view('Could you help me choose a karaoke machine?\n\nThank you,\nBuyer\nBreak X1 enthusiast')
        value = ensure(self.s, view, 'buyer@example.com')
        self.assertEqual(value['models'], [], 'A signature product mention became the current inquiry')


class IndependentInquiryWriteRace(unittest.TestCase):
    import test_workbench as _wb
    ready = _wb.TestWorkbench.ready
    setUp = _wb.TestWorkbench.setUp
    tearDown = _wb.TestWorkbench.tearDown

    def test_sn_only_save_is_bound_to_original_inquiry_without_marking_model_manual(self):
        from unittest.mock import AsyncMock, patch
        import test_api
        self.data['turns'] = [{'id': 'm1', 'sender': 'alex@example.com', 'role': 'customer',
                               'body': 'My Shell S1 needs help.'}]
        with patch('app.customer_erp.current', AsyncMock(return_value={'status': 'not_needed', 'orders': []})):
            old = self.client.get('/review/threads/t1/customer-profile', headers=test_api.HEADERS).json()
            self.data['turns'].append({'id': 'm2', 'sender': 'alex@example.com', 'role': 'customer',
                                       'body': 'New question about another device. I do not know its model.'})
            new = self.client.get('/review/threads/t1/customer-profile', headers=test_api.HEADERS).json()
            payload = {'email': old['email'], 'revision': old['profile']['revision'], 'confirmed': True,
                       'inquiry_revision': old['inquiry']['revision'], 'fields': {'serial_number': 'NEWDEVICE001'},
                       'purchases': [{'id': r['id']} for r in old['profile']['purchases']]}
            rejected = self.client.put('/review/threads/t1/customer-profile', headers=test_api.HEADERS, json=payload)
            self.assertEqual(rejected.status_code, 409, rejected.text)
            payload['inquiry_revision'] = new['inquiry']['revision']
            payload['revision'] = new['profile']['revision']
            saved = self.client.put('/review/threads/t1/customer-profile', headers=test_api.HEADERS, json=payload)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()['fields']['serial_number'], 'NEWDEVICE001')
            self.assertEqual(saved.json()['inquiry']['models'], [])
            self.assertFalse(saved.json()['inquiry']['manual'])
