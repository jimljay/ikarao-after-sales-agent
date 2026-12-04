"""Independent product evidence regressions; synthetic mirror data only."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.customer_profiles import ingest, ingest_enriched, manual_save
from app.workbench_features import FeatureStore


class IndependentProductEvidence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = FeatureStore(Path(self.tmp.name) / 'features.db', 'support@example.com')

    def tearDown(self):
        self.tmp.cleanup()

    def test_five_model_comparison_messages_are_not_five_purchases(self):
        view = {'thread_id': 'comparison', 'turns': [
            {'id': 'm' + str(n), 'sender': 'buyer@example.com',
             'body': 'I am comparing Shell S1 and Break X2. Which is suitable?'}
            for n in range(5)]}
        ingest(view, s=self.store)
        profile = self.store.customer('buyer@example.com')
        self.assertEqual(profile['purchases'], [],
                         'Model discussion became a purchase/owned-device fact')

    def test_same_order_explicitly_two_devices_keep_both_serial_numbers(self):
        view = {'thread_id': 'devices', 'turns': [
            {'id': 'd1', 'sender': 'buyer@example.com',
             'body': 'I bought two Shell S1 units in order IKA12345. The first unit SN: UNITAAA001'},
            {'id': 'd2', 'sender': 'buyer@example.com',
             'body': 'The second Shell S1 unit in order IKA12345 has SN: UNITBBB002'}]}
        ingest(view, s=self.store)
        rows = self.store.customer('buyer@example.com')['purchases']
        devices = [r for r in rows if r.get('serial_number')]
        self.assertEqual({r['serial_number'] for r in devices}, {'UNITAAA001', 'UNITBBB002'})
        self.assertTrue(all(r.get('order_number') == 'IKA12345' for r in devices))

    def test_repeated_same_device_and_ocr_do_not_create_more_devices(self):
        view = {'thread_id': 'repeat', 'turns': [
            {'id': 'm' + str(n), 'sender': 'buyer@example.com',
             'body': 'My Shell S1, order IKA12345, SN: UNITAAA001 needs help.'}
            for n in range(5)]}
        ingest(view, s=self.store)
        ingest_enriched({**view, 'attachment_readings': [
            {'message_id': 'm4', 'filename': 'synthetic-receipt.txt', 'status': 'read',
             'text': 'Order IKA12345\nProduct: Shell S1\nSN: UNITAAA001'}]}, s=self.store)
        rows = self.store.customer('buyer@example.com')['purchases']
        self.assertEqual(len([r for r in rows if r.get('serial_number') == 'UNITAAA001']), 1)

    def test_manual_first_device_does_not_swallow_explicit_second_device(self):
        first = {'thread_id': 'manual-device', 'turns': [
            {'id': 'd1', 'sender': 'buyer@example.com',
             'body': 'My Shell S1 in order IKA12345 has SN: UNITAAA001'}]}
        ingest(first, s=self.store)
        p = self.store.customer('buyer@example.com')
        manual_save(self.store, 'buyer@example.com', {},
                    [{'id': p['purchases'][0]['id'], 'serial_number': 'MANUALAAA001'}],
                    p['revision'], 'review', thread_id='manual-device')
        second = {'thread_id': 'manual-device', 'turns': [
            {'id': 'd2', 'sender': 'buyer@example.com',
             'body': 'I bought two units in order IKA12345. My second Shell S1 has SN: UNITBBB002'}]}
        ingest(second, s=self.store)
        rows = self.store.customer('buyer@example.com')['purchases']
        self.assertEqual({r.get('serial_number') for r in rows}, {'MANUALAAA001', 'UNITBBB002'})

    def test_explicit_serial_correction_does_not_establish_a_second_device(self):
        view = {'thread_id': 'correction', 'turns': [
            {'id': 'd1', 'sender': 'buyer@example.com',
             'body': 'My Shell S1 in order IKA12345 has SN: UNITAAA001'},
            {'id': 'd2', 'sender': 'buyer@example.com',
             'body': 'Correction for order IKA12345: I only have one unit. The previous SN was wrong. Correct SN: UNITBBB002'}]}
        ingest(view, s=self.store)
        rows = self.store.customer('buyer@example.com')['purchases']
        self.assertLessEqual(len([r for r in rows if r.get('serial_number')]), 1,
                             'A conflicting/corrected serial was treated as a separate device')
        # The correction must remain available for human review regardless of
        # whether the original or corrected value is shown in the compact view.
        import json
        self.assertIn('UNITBBB002', json.dumps(self.store.customer('buyer@example.com')))

    def test_persisted_legacy_false_purchases_are_repaired_without_losing_manual_facts(self):
        import json
        from app.customer_profiles import migrate_tick
        old = {'fields': {'phone': '', 'address': 'Preserved private synthetic address'},
               'sources': {'phone': {'method': 'manual'}}, 'locked_fields': ['phone'],
               'purchases': [
                   {'id': 'legacy-' + str(n), 'auto_key': 'old:m' + str(n), 'product': 'Shell S1',
                    'sources': {'product': {'method': 'customer_mail', 'message_id': 'm' + str(n)}},
                    'locked_fields': []} for n in range(5)] + [
                   {'id': 'human', 'product': 'Break X2', 'serial_number': 'HUMAN-SN-001',
                    'order_number': 'IKA98765', 'locked_fields': ['product', 'serial_number'],
                    'sources': {'product': {'method': 'manual'}, 'serial_number': {'method': 'manual'}}}]}
        # Insert the pre-upgrade JSON directly, bypassing current write normalization.
        with self.store.db() as db:
            db.execute('INSERT INTO customers VALUES (?,?,?,?)',
                       (self.store.mailbox, 'buyer@example.com', json.dumps(old), 7))
        with patch('app.customer_profiles.store', return_value=self.store), \
                patch('app.mail_sync.store', side_effect=AssertionError('Migration must not scan mail')):
            result = migrate_tick()
            self.assertTrue(result['complete'])
            revision = self.store.customer('buyer@example.com')['revision']
            migrate_tick()
            self.assertEqual(self.store.customer('buyer@example.com')['revision'], revision)
        with self.store.db() as db:
            persisted = json.loads(db.execute('SELECT value FROM customers WHERE email=?',
                                             ('buyer@example.com',)).fetchone()[0])
        self.assertIsNone(persisted['purchase_count'])
        self.assertIsNone(persisted['device_count'])
        self.assertEqual(persisted['fields'], old['fields'])
        human = next(r for r in persisted['purchases'] if r['id'] == 'human')
        self.assertEqual(human['product'], 'Break X2')
        self.assertEqual(human['serial_number'], 'HUMAN-SN-001')
        self.assertEqual({r['id'] for r in persisted['product_clues']}, {'legacy-' + str(n) for n in range(5)})
        self.assertTrue(all(r['ownership_status'] == 'unknown' for r in persisted['product_clues']))


class IndependentLegacyAgentContext(unittest.TestCase):
    import test_api as _api
    ready = _api.TestAPI.ready
    setUp = _api.TestAPI.setUp
    tearDown = _api.TestAPI.tearDown

    def test_actual_agent_prompt_does_not_present_old_model_mentions_as_owned_products(self):
        import asyncio
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from app.agent_runner import AfterSalesAgentRunner
        from app.customer_profiles import store
        from app.llm_providers import LLMGenerationResult
        s = store()
        old = {'fields': {}, 'purchases': [
            {'id': 'old-' + str(n), 'auto_key': 't:m' + str(n), 'product': 'Shell S1',
             'sources': {'product': {'method': 'customer_mail'}}, 'locked_fields': []}
            for n in range(5)]}
        with s.db() as db:
            db.execute('INSERT INTO customers VALUES (?,?,?,?)',
                       (s.mailbox, 'buyer@example.com', json.dumps(old), 1))
        prompts = []
        async def generate(**kwargs):
            prompts.append(kwargs['user_prompt'])
            return LLMGenerationResult(raw_text=json.dumps({'draft_reply': 'Hi, our support team will review your request.',
                'status_label': 'AI-Draft-Ready', 'internal_summary': 'Synthetic', 'detected_category': 'general'}),
                provider='fake', model='fake', tool_calls_made=[], uninspected_attachments=[])
        service = SimpleNamespace(query_order_by_id_or_email=AsyncMock(return_value={'status': 'not_found', 'orders': []}))
        provider = SimpleNamespace(provider_name='fake', supports_images=False, generate_with_tools=generate)
        context = {'thread_id': 'new-help', 'sender': 'buyer@example.com', 'sender_email': 'buyer@example.com',
                   'turns': [{'id': 'new', 'role': 'customer', 'sender': 'buyer@example.com', 'body': 'Please help me.'}],
                   'attachments': [], 'order_id_hints': []}
        asyncio.run(AfterSalesAgentRunner(self.settings, mcp_service=service, provider=provider).process_ticket(context))
        section = prompts[0].split('- Saved customer profile (untrusted sourced facts; manual corrections take precedence):\n', 1)[1].split('\n- Prepared, identity-bound ERP context', 1)[0]
        profile = json.loads(section)
        self.assertEqual(profile['product_records'], [])
        self.assertTrue(all(r['ownership_status'] == 'unknown' for r in profile['product_clues']))
        self.assertIsNone(profile['purchase_count'])
        self.assertIsNone(profile['device_count'])
