import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from app import mail_ad_gate as gate, ticket_triage, ticket_triage_worker, main
from app.mail_priority import fields
from app.mail_archive import MailArchive
from app.mail_ad_backfill import reconcile
from test_mail_outreach import turn, view, NEWS, BOX, TIME


def verdict(kind,quote,action_quote='Join now to unlock rewards'):
    return dict(kind=kind,exchange='sender_promotes_to_recipient',action_quote=action_quote,action='optional_offer',consequence='optional_benefit_only',
                open_customer_request=False,quote=quote)


class ModelCampaign(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=MailArchive(str(Path(tmp.name)/'archive.db'),BOX)
        self.provider=SimpleNamespace(generate_with_tools=AsyncMock())
        self.settings=SimpleNamespace(llm_api_key='synthetic',llm_model='fixture',support_email=BOX)
        self.turn=turn('news@example.test',NEWS.replace('Unsubscribe.',''))
        self.ctx={**view(self.turn),'thread_id':'t'}
        self.save()

    def save(self):
        self.store.save(self.ctx,dict(reply_state='pending',latest_customer_message_id=self.ctx['turns'][-1]['id']),[])

    def summary(self):
        with self.store.connection() as db:
            return json.loads(db.execute('select summary from mail_threads').fetchone()[0])

    def rate(self, data):
        self.provider.generate_with_tools.return_value=SimpleNamespace(raw_text=json.dumps(data))
        return asyncio.run(gate.decide(self.store,'t','m',gate.inputs(self.ctx,BOX),self.settings,self.provider))

    def write_summary(self, summary):
        with self.store.connection() as db:
            db.execute("UPDATE mail_threads SET summary=? WHERE mailbox=? AND id='t'", (json.dumps(summary), BOX))

    def test_active_danger_vetoes_cached_and_offline_promotion_until_manual_downgrade(self):
        self.turn['body'] = NEWS
        self.save()
        source = gate.inputs(self.ctx, BOX)
        self.assertEqual(gate.prior_result(source), 'pure_promotion')
        base = self.summary()
        base['ad_decision'] = dict(mid='m', key=source[0], status='ready', kind='pure_promotion')
        verified = dict(mid='m', schema=ticket_triage.SCHEMA, status='ready',
                        input_hash=base['triage_input_hash'], kind='active_danger')
        with patch('app.mail_sync.store', return_value=self.store):
            for signal in (dict(priority_safety='active'), dict(ticket_triage=verified)):
                for parent, rank, veto in (('old', 3, True), ('m', 5, True), ('m', 4, False)):
                    with self.subTest(signal=list(signal), parent=parent, rank=rank):
                        summary = dict(base, **signal, priority_override=dict(message_id=parent, priority=rank))
                        self.write_summary(summary)
                        expected = 'uncertain' if veto else 'pure_promotion'
                        self.assertEqual(gate.effective_result(summary, 'm'), expected)
                        self.assertEqual(gate.already_confirmed(self.ctx, BOX, 't'), not veto)
                        self.assertEqual(gate._offline_result(self.store, 't', 'm', source), expected)
                        self.assertEqual(gate._claim(self.store, 't', 'm', source[0]),
                                         (None, 'active_danger' if veto else 'pure_promotion'))
                        self.assertEqual(asyncio.run(gate.decide(self.store, 't', 'm', source,
                                                                 self.settings, self.provider)), expected)
                        ctx = dict(self.ctx, turns=[self.turn, dict(id='draft', role='draft')])
                        self.assertEqual(asyncio.run(gate.before_draft(ctx, self.settings, self.provider)), expected)
        self.provider.generate_with_tools.assert_not_awaited()

    def test_danger_verified_during_ad_lease_fences_late_promotion(self):
        base = self.summary()
        for rank in (5, 4):
            with self.subTest(rank=rank):
                self.write_summary(base)
                mark, _ = gate._claim(self.store, 't', 'm', base['ad_input'])
                summary = self.summary()
                summary['ticket_triage'] = dict(mid='m', schema=ticket_triage.SCHEMA, status='ready',
                                                input_hash=summary['triage_input_hash'], kind='active_danger')
                summary['priority_override'] = dict(message_id='m', priority=rank)
                self.write_summary(summary)
                self.assertEqual(gate._finish(self.store, 't', mark, 'pure_promotion', 'fixture'), rank < 5)
                self.assertEqual(gate.cached(self.summary(), 'm'), 'uncertain' if rank == 5 else 'pure_promotion')

    def test_seller_quote_call_to_action_is_not_a_buyer_request(self):
        pitch = 'Our factory makes speakers. See our wholesale price list. Request a quote today.'
        self.assertIsNone(gate._BUYER.search(pitch))
        self.assertEqual(gate.prior_result(gate.inputs(view(turn(body=pitch)), BOX)), 'pure_promotion')

    def test_manufacturer_requesting_our_price_list_is_not_promotion(self):
        subject = 'Please send us your price list'
        body = 'We manufacture audio products and would like to add Ikarao to our catalogue.'
        message = dict(turn(body=body), subject=subject)
        source = gate.inputs(view(message), BOX)
        self.assertIsNotNone(source)
        self.assertFalse(source[2])
        self.assertNotEqual(gate.prior_result(source), 'pure_promotion')

    def test_buyer_requests_take_precedence_over_supplier_and_trade_terms(self):
        pitch = 'Our factory makes speakers. See our wholesale price list.'
        self.assertTrue(gate._supplier_offer(pitch))
        self.assertEqual(gate.prior_result(gate.inputs(view(turn(body=pitch)), BOX)), 'pure_promotion')
        for request in ('Please send us your price list', 'add Ikarao to our catalogue'):
            for part in ('subject', 'body'):
                with self.subTest(request=request, part=part):
                    row = dict(subject='Trade', body=pitch)
                    row[part] += '. ' + request
                    self.assertFalse(gate._supplier_offer(row['body'], row['subject']))
                    data = dict(open_customer_request=True, action='service_action', service_quote=request)
                    self.assertTrue(gate._grounded_service_request(data, row))
                    t = {**turn(), **row}
                    self.assertEqual(gate.prior_result(gate.inputs(view(t), BOX)), 'uncertain')

    def test_model_before_priority_and_draft_share_grounded_verdict(self):
        self.assertNotEqual(fields(self.summary(),'m',TIME)['business_priority'],1)
        self.assertEqual(self.rate(verdict('pure_promotion','Claim your exclusive VIP rewards')), 'pure_promotion')
        with patch('app.mail_sync.store',return_value=self.store):
            self.assertTrue(gate.already_confirmed(self.ctx, BOX, 't'))
            self.assertEqual(asyncio.run(gate.before_draft(self.ctx,self.settings,self.provider)), 'pure_promotion')
        out=fields(self.summary(),'m',TIME+120*3600000)
        self.assertEqual(out['business_priority'],1)
        self.assertIsNone(out['priority_deadline_ms'])
        self.assertIsNone(out['priority_wait_hours'])
        self.provider.generate_with_tools.assert_awaited_once()
        self.save()
        self.assertEqual(gate.cached(self.summary(),'m'),'pure_promotion')
        updated=self.summary()
        updated['priority_override']=dict(message_id='m',priority=4,reason='人工')
        self.assertEqual(fields(updated,'m')['business_priority'],4)

    def test_failure_does_not_demote_or_immediately_retry(self):
        self.provider.generate_with_tools.side_effect=TimeoutError
        self.assertEqual(self.rate({}),'uncertain')
        self.assertEqual(self.rate({}),'uncertain')
        self.assertEqual(self.summary()['ad_decision']['status'],'retry')
        self.provider.generate_with_tools.assert_awaited_once()
        self.assertNotEqual(fields(self.summary(),'m')['business_priority'],1)

    def test_uncertain_or_invented_quote_has_no_effect(self):
        self.assertEqual(self.rate(verdict('pure_promotion','invented offer')), 'uncertain')
        self.assertGreater(fields(self.summary(),'m')['business_priority'],1)

    def test_late_result_after_real_buyer_reply_cannot_suppress_it(self):
        key=gate.inputs(self.ctx,BOX)[0]
        mark,_=gate._claim(self.store,'t','m',key)
        self.ctx['turns'].append(turn('buyer@example.test','My order never arrived. Please help.',mid='new'))
        self.save()
        self.assertFalse(gate._finish(self.store,'t',mark,'pure_promotion','fixture'))
        self.assertIsNone(gate.cached(self.summary(),'new'))
        self.assertFalse(gate.inputs(self.ctx,BOX)[2])

    def test_seed_uses_mirror_idempotently_and_preserves_manual_and_draft(self):
        with self.store.connection() as db:
            db.execute("""update mail_threads set recent=1,summary=json_set(json_remove(summary,'$.ad_input'),
                       '$.priority_code','promotion','$.draft_id','existing','$.priority_override',
                       json('{"message_id":"m","priority":4,"reason":"human"}'))""")
            self.assertEqual(reconcile(db)['eligible'],1)
            self.assertEqual(reconcile(db,apply=True)['prepared'],1)
            self.assertFalse(reconcile(db,apply=True))
        self.assertEqual(self.summary()['draft_id'],'existing')
        self.assertEqual(fields(self.summary(),'m')['business_priority'],4)

    def test_unseen_non_english_offer_and_scoped_sender_reach_model(self):
        self.ctx['turns'][0]['body']='Campaña voluntaria para suscriptores. Canjee su regalo de temporada.'
        self.save()
        self.assertEqual(self.rate(verdict('pure_promotion','Canjee su regalo de temporada','Campaña voluntaria para suscriptores')), 'pure_promotion')
        kwargs=self.provider.generate_with_tools.await_args.kwargs
        self.assertIn('example.test',kwargs['user_prompt'])
        self.assertNotIn('news@',kwargs['user_prompt'])
        self.assertEqual(kwargs['tools'],[])
        self.assertEqual(kwargs['attachments'],[])

    def test_worker_gates_formal_score_before_triage_and_reuses_verdict(self):
        with self.store.connection() as db:
            db.execute("update mail_threads set recent=1,summary=json_set(summary,'$.ad_pending_until',?)",
                       (TIME/1000+90,))
        self.assertIsNone(fields(self.summary(),'m',TIME)['business_priority'])
        self.assertIsNone(ticket_triage_worker.claim(self.store,TIME/1000,after_gate=True))
        self.provider.generate_with_tools.return_value=SimpleNamespace(raw_text=json.dumps(
            verdict('pure_promotion','Claim your exclusive VIP rewards')))
        with patch('app.llm_providers.build_llm_provider',return_value=self.provider):
            asyncio.run(gate.next_pending(self.store,self.settings))
            asyncio.run(gate.next_pending(self.store,self.settings))
        self.provider.generate_with_tools.assert_awaited_once()
        self.assertEqual(fields(self.summary(),'m',TIME)['business_priority'],1)
        self.assertIsNone(ticket_triage_worker.claim(self.store,TIME/1000,after_gate=True))

    def test_registered_runtime_intake(self):
        with patch.object(main,'_agent_runner',None):
            self.assertIs(main.get_agent_runner().mail_intake,gate.before_draft)

    def test_expired_final_lease_returns_to_normal_scoring_and_fences_old_writer(self):
        key=gate.inputs(self.ctx,BOX)[0]
        for n in range(3):
            with patch('time.time',return_value=100+61*n):
                mark,_=gate._claim(self.store,'t','m',key)
                self.assertEqual(mark['attempts'],n+1)
        with patch('time.time',return_value=400):
            self.assertEqual(gate._claim(self.store,'t','m',key),(None,'uncertain'))
        self.assertEqual(self.summary()['ad_decision']['status'],'exhausted')
        self.assertFalse(gate._finish(self.store,'t',mark,'pure_promotion','fixture'))
        self.assertIsNotNone(ticket_triage_worker.claim(self.store,400,after_gate=True))

    def test_legacy_confirmed_row_does_not_queue_draft_before_migration(self):
        self.ctx['turns'][0]['body']=NEWS
        self.save()
        with self.store.connection() as db:
            db.execute("""UPDATE mail_threads SET summary=json_remove(
                json_set(summary,'$.priority_code','promotion'),'$.ad_input','$.ad_prior_key')""")
        with patch('app.mail_sync.store',return_value=self.store), patch.dict('os.environ',MAIL_AD_MODEL_GATE_ENABLED='false'):
            self.assertTrue(gate.already_confirmed(self.ctx,BOX,'t'))
            self.ctx['turns'][0]['body']='I require help with my speaker.'
            self.assertFalse(gate.already_confirmed(self.ctx,BOX,'t'))

    def test_current_support_in_a_supplier_email_survives_worker_and_draft(self):
        body='Our factory manufactures speakers. Our wholesale catalogue is ready.'
        for place in ('subject','body'):
            for mode in ('model_reports_promotion','timeout'):
                with self.subTest(place=place,mode=mode):
                    t=self.ctx['turns'][0]
                    t.update(id=place+'-'+mode,subject='Our wholesale range',body=body)
                    t[place]+=' Could you send me a replacement?'
                    self.save()
                    provider=SimpleNamespace(generate_with_tools=AsyncMock(
                        side_effect=TimeoutError if mode=='timeout' else None,
                        return_value=SimpleNamespace(raw_text=json.dumps(verdict(
                            'pure_promotion','Our factory manufactures speakers.','Our wholesale catalogue is ready.')))))
                    actual=asyncio.run(gate.decide(self.store,'t',t['id'],gate.inputs(self.ctx,BOX),self.settings,provider))
                    provider.generate_with_tools.assert_awaited_once()
                    self.assertNotEqual(actual,'pure_promotion')
                    self.assertGreater(fields(self.summary(),t['id'],TIME)['business_priority'],1)
                    self.assertEqual(self.summary()['ad_decision']['status'],'retry' if mode=='timeout' else 'ready')
                    with patch('app.mail_sync.store',return_value=self.store):
                        self.assertFalse(gate.already_confirmed(self.ctx,BOX,'t'))
                        self.assertNotEqual(asyncio.run(gate.before_draft(self.ctx,self.settings,provider)),'pure_promotion')
                    provider.generate_with_tools.assert_awaited_once()
