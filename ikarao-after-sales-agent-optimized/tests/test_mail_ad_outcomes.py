"""Opened business regressions, never independent holdout material."""
import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

from app import mail_ad_gate as gate
from app.mail_archive import MailArchive
from app.mail_priority import fields,projection
from test_mail_outreach import BOX, NEWS, TIME, turn, view


class PendingCampaigns(unittest.TestCase):
    def test_object_ad_input_is_exhausted_immediately_and_never_reselected(self):
        settings = SimpleNamespace(llm_api_key='synthetic', llm_model='fixture')
        with tempfile.TemporaryDirectory() as tmp:
            store = MailArchive(str(Path(tmp) / 'archive.db'), BOX)
            ctx = dict(view(turn('news@example.test', NEWS)), thread_id='broken')
            store.save(ctx, dict(reply_state='pending', latest_customer_message_id='m'), [])
            with store.connection() as db:
                db.execute("""UPDATE mail_threads SET recent=1,
                              summary=json_set(summary,'$.ad_input',json('{}'))""")

            with patch.object(gate, '_quarantine', wraps=gate._quarantine) as quarantine, \
                    patch.object(gate, 'decide') as decide, patch('time.time', return_value=1000) as now:
                asyncio.run(gate.next_pending(store, settings))
                with store.connection() as db:
                    summary = json.loads(db.execute('SELECT summary FROM mail_threads').fetchone()[0])
                entry = summary['ad_decision']
                self.assertEqual(entry['status'], 'exhausted')
                self.assertEqual(entry['kind'], 'uncertain')
                quarantine.reset_mock()
                for instant in (1001, entry['next'] + 1):
                    now.return_value = instant
                    asyncio.run(gate.next_pending(store, settings))
                quarantine.assert_not_called()
                decide.assert_not_awaited()

    def test_invalid_inputs_back_off_and_exhaust_without_blocking_healthy_rows(self):
        settings = SimpleNamespace(llm_api_key='synthetic', llm_model='fixture')
        for fault in ('corrupt_snapshot', 'mismatched_key'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                store = MailArchive(str(Path(tmp) / 'archive.db'), BOX)
                for tid in ('danger', 'broken', 'healthy'):
                    ctx = dict(view(turn('news@example.test', NEWS, mid=tid)), thread_id=tid)
                    store.save(ctx, dict(reply_state='pending', latest_customer_message_id=tid), [])
                with store.connection() as db:
                    db.execute("""UPDATE mail_threads SET recent=1,
                        latest_ms=CASE id WHEN 'danger' THEN 3 WHEN 'broken' THEN 2 ELSE 1 END""")
                    db.execute("""UPDATE mail_threads SET summary=json_set(summary,'$.priority_safety','active')
                                  WHERE id='danger'""")
                    if fault == 'corrupt_snapshot':
                        db.execute("UPDATE mail_threads SET snapshot=? WHERE id='broken'", (b'bad-zlib',))
                    else:
                        db.execute("""UPDATE mail_threads SET summary=json_set(summary,'$.ad_input','wrong')
                                      WHERE id='broken'""")

                def decision(tid):
                    with store.connection() as db:
                        raw = db.execute('SELECT summary FROM mail_threads WHERE id=?', (tid,)).fetchone()[0]
                    return json.loads(raw).get('ad_decision')

                with patch('app.mail_ad_gate.judge', return_value='pure_promotion') as judge, \
                        patch('app.llm_providers.build_llm_provider'), patch('time.time', return_value=1000) as now:
                    for attempt, status in enumerate(('retry', 'retry', 'exhausted'), 1):
                        asyncio.run(gate.next_pending(store, settings))
                        entry = decision('broken')
                        self.assertEqual((entry['attempts'], entry['status'], entry['kind']),
                                         (attempt, status, 'uncertain'))
                        if attempt == 1:
                            judge.assert_not_awaited()
                            asyncio.run(gate.next_pending(store, settings))
                            self.assertEqual(decision('healthy')['kind'], 'pure_promotion')
                            self.assertEqual(decision('broken'), entry)
                        now.return_value = entry['next'] + 1
                    asyncio.run(gate.next_pending(store, settings))
                    self.assertEqual(decision('broken'), entry)
                    self.assertIsNone(decision('danger'))
                    judge.assert_awaited_once()


class DirectionAndFallback(unittest.TestCase):
    def summary(self,t):
        s=dict(reply_state='pending',latest_customer_message_id=t['id'])
        s.update(projection(view(t),s,BOX))
        return s

    def test_fallback_is_bound_to_message_and_digest_and_yields_to_customer_verdict(self):
        t=turn('news@example.test',NEWS)
        s=self.summary(t)
        for status in ('running','retry','exhausted'):
            s['ad_decision']=dict(mid='m',key=s['ad_input'],status=status)
            self.assertEqual(fields(s,'m',TIME+7*86400000)['business_priority'],1)
        old=s['ad_input']
        revised={**t,'body':'Could I stock your products and have you ship directly to buyers?'}
        s.update(projection(view(revised),s,BOX))
        self.assertNotEqual(s['ad_input'],old)
        self.assertGreater(fields(s,'m',TIME)['business_priority'],1)
        self.assertFalse(gate.preserved({**s,'ad_prior_key':old},'m'))
        self.assertIsNone(fields(s,'new',TIME)['business_priority'])
        s=self.summary(t)
        s['ad_decision']=dict(mid='m',key=s['ad_input'],status='ready',kind='customer_action')
        self.assertGreater(fields(s,'m',TIME)['business_priority'],1)

    def test_sender_with_no_reply_address_can_be_scored_without_reply_eligibility(self):
        t=turn('no-reply@example.test',NEWS,profile_eligible=False)
        s=self.summary(t)
        self.assertTrue(s['ad_input'])
        self.assertEqual(fields(s,'m',TIME)['business_priority'],1)
        from app.mail_priority import scoped_input
        self.assertIsNone(scoped_input(view(t),'m',BOX))
        self.assertIsNone(gate.score_context(view(t,turn('buyer@example.test','Actual question','x')),'m',BOX))
        self.assertIsNone(gate.score_context(view({**t,'truncated':True}),'m',BOX))

    def test_model_must_identify_both_direction_and_grounded_requested_action(self):
        cases = [
            ('Does this include a membership with the speaker?', 'buyer_seeking_our_goods'),
            ('We would like to stock your speakers and discuss fulfilment.', 'bilateral_trade'),
            ('Your inbox has a new sorting feature. It is already enabled.', 'informational'),
        ]
        for body,exchange in cases:
            src=gate.inputs(view(turn('staff@example.test',body)),BOX)
            def classify(ex,quote):
                provider=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(
                    raw_text=json.dumps(dict(kind='pure_promotion',exchange=ex,action='optional_offer',
                        consequence='none',open_customer_request=False,quote=body[:12],action_quote=quote)))))
                return asyncio.run(gate.judge(src,provider))
            self.assertEqual(classify(exchange,body[-15:]),'uncertain')
            self.assertEqual(classify('sender_promotes_to_recipient','A fictitious sales pitch'),'uncertain')

    def test_seller_followup_and_feature_words_alone_do_not_disqualify_an_offer(self):
        t=turn('vendor@example.test','We supply sound equipment for retailers. Contact our sales team for your speakers.',)
        src=gate.inputs(view({**t,'subject':'Re: Our product catalogue'}),BOX)
        self.assertTrue(src[2])
        self.assertEqual(gate.prior_result(src),'uncertain')

    def test_sender_identity_is_bound_even_with_the_same_domain_body_and_message_id(self):
        first=turn('first@example.test',NEWS)
        second={**first,'sender':'second@example.test'}
        self.assertNotEqual(gate.inputs(view(first),BOX)[0],gate.inputs(view(second),BOX)[0])

    def test_existing_same_parent_promotion_survives_first_read_before_backfill(self):
        s=self.summary(turn('news@example.test',NEWS))
        s.update(priority_code='promotion', priority_waiting_ms=TIME)
        s.pop('ad_input')
        self.assertEqual(fields(s,'m',TIME+7*86400000)['business_priority'],1)
        self.assertIsNone(fields(s,'new',TIME)['business_priority'])

    def test_model_switch_retains_narrow_production_rule_only(self):
        ordinary=self.summary(turn('news@example.test',NEWS.replace('Unsubscribe.','')))
        previous=self.summary(turn('news@example.test',NEWS))
        for s in (ordinary,previous):
            s['ad_decision']=dict(mid='m',key=s['ad_input'],status='ready',kind='pure_promotion')
        with patch.dict('os.environ',MAIL_AD_MODEL_GATE_ENABLED='false'):
            self.assertGreater(fields(ordinary,'m',TIME)['business_priority'],1)
            self.assertEqual(fields(previous,'m',TIME)['business_priority'],1)

    def test_promotion_requires_direction_for_bundles_and_installed_product_guides(self):
        for body in ('Purchase speaker with free streaming subscription',
                     'Thank you for installing the app. Use our setup guide to learn how to manage your account.'):
            src=gate.inputs(view(turn('person@example.test',body)), BOX)
            self.assertFalse(src[2])
            self.assertEqual(gate.prior_result(src),'uncertain')

    def test_supplier_selling_and_retailer_buying_have_opposite_directions(self):
        def source(body):
            return gate.inputs(view(turn('business@example.test',body)), BOX)
        self.assertEqual(gate.prior_result(source('Our factory makes speakers. See our wholesale price list.')), 'pure_promotion')
        self.assertEqual(gate.prior_result(source('We stock your products. Please send us your wholesale price list.')), 'uncertain')

    def test_valid_notice_cannot_undo_same_message_confirmed_offer(self):
        src=gate.inputs(view(turn('news@example.test',NEWS)), BOX)
        self.assertEqual(gate.prior_result(src),'pure_promotion')
        for kind in ('notice','customer_action'):
            llm=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(
                raw_text=json.dumps(dict(kind=kind,open_customer_request=True,service_quote='An unrelated quote')))))
            self.assertEqual(asyncio.run(gate.judge(src,llm)), 'pure_promotion')

    def test_same_source_sentence_can_state_both_offer_and_action(self):
        body='Réservez votre place au salon professionnel annuel. Entrée facultative.'
        src=gate.inputs(view(turn('events@example.test',body)),BOX)
        phrase='Réservez votre place au salon professionnel annuel.'
        data=dict(kind='pure_promotion',exchange='sender_promotes_to_recipient',action='optional_offer',
                  consequence='optional_benefit_only',open_customer_request=False,quote=phrase,action_quote=phrase)
        provider=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text=json.dumps(data))))
        self.assertEqual(asyncio.run(gate.judge(src,provider)),'pure_promotion')
        self.assertTrue(gate._source_excerpt('Join our conference at [redacted]','Join our conference at [redacted]'))
        self.assertFalse(gate._source_excerpt('At [redacted]','At [redacted]'))
        self.assertFalse(gate._source_excerpt(body,'Invented invitation'))

    def test_independent_service_action_vetoes_catalogue_across_subject_and_body(self):
        offer='We manufacture sound equipment. Our wholesale catalogue is attached.'
        for subject,body in (
            ('My screen is damaged',offer),
            ('Our catalogue',offer+' The microphone cuts out in the middle of each song.'),
            ('Our catalogue',offer+' Could you investigate what happened to my case?'),
            ('报价资料',offer+' 我需要更换麦克风。'),
            ('Our catalogue',offer+' Here are the photos you requested for our claim.'),
        ):
            t={**turn('trade@example.test',body),'subject':subject}
            src=gate.inputs(view(t),BOX)
            with self.subTest(subject=subject,body=body):
                self.assertFalse(src[2])
                self.assertEqual(gate.prior_result(src),'uncertain')
                self.assertGreater(fields(self.summary(t),'m',TIME)['business_priority'],1)
        quoted=offer+'\n----- Original message -----\nMy microphone is broken.'
        self.assertEqual(gate.prior_result(gate.inputs(view(turn('trade@example.test',quoted)),BOX)),'pure_promotion')

    def test_grounded_customer_action_can_come_from_subject_or_body(self):
        offer='May I send our wholesale catalogue?'
        row=dict(body=offer,subject='Could you check on my outstanding case?')
        data=dict(kind='customer_action',open_customer_request=True,action='service_action',
                  exchange='existing_service',consequence='service_impact')
        self.assertTrue(gate._grounded_service_request(dict(data,service_quote=row['subject']),row))
        self.assertFalse(gate._grounded_service_request(dict(data,service_quote=offer),row))
        self.assertFalse(gate._grounded_service_request(dict(data,service_quote='My order never arrived'),row))
