"""Current action, semantic evidence, clocks and corrections go through the normal mirror."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import ticket_triage as tt, ticket_triage_worker as worker
from app.agent_runner import AfterSalesAgentRunner, SAFETY_HOLDING_REPLIES
from app.config import Settings
from app.llm_providers import LLMGenerationResult
from app.mail_priority import fields
from app.turn_priority import POLICY
from test_inbox_priority_language_v3 import msg,START,HOUR
import test_ticket_triage as fixtures
from test_ticket_triage import Model

class WorkflowPriority(unittest.TestCase):
    setUp=fixtures.TicketTriage.setUp
    save=fixtures.TicketTriage.save
    summary=fixtures.TicketTriage.summary
    run_worker=fixtures.TicketTriage.run_worker

    def test_double_cancel_during_priority_put_holds_lock_until_edit_commits(self):
        from app import review_routes

        turn = msg('Which cable can I use?')
        self.save(turn)
        mid = turn['id']
        current = self.store.turn_rating('t', mid)
        payload = review_routes.PriorityEdit(message_id=mid, revision=current['priority_revision'],
                                             priority=3, reason='Manual review')
        request = SimpleNamespace(state=SimpleNamespace(actor={'id': 'reviewer'}))
        with patch('app.mail_sync.store', return_value=self.store):
            operation = review_routes.change_thread_priority('t', payload, request)
            asyncio.run(fixtures.assert_cancelled_write_locked(self, operation, self.store, 'turn_rating'))
        saved = self.store.turn_rating('t', mid)
        self.assertEqual((saved['priority_source'], saved['business_priority'], saved['priority_reason']),
                         ('manual', 3, 'Manual review'))
        with self.store.connection() as db:
            rows = db.execute('SELECT thread_id, message_id, actor FROM mail_priority_audit').fetchall()
        self.assertEqual([tuple(row) for row in rows], [('t', mid, 'reviewer')])

    def rate(self,turns,values,refs=None):
        self.save(*turns)
        def answer(rows):
            picks=refs or [len(rows)-1]*3
            return {k:dict(value=v,turn=i,quote=rows[i]['text'].split('\n')[0])
                    for (k,v),i in zip(zip(('goal','fact','impact'),values),picks)}
        self.provider=Model(answer)
        self.assertTrue(self.run_worker())
        s=self.summary()
        self.assertEqual(s['ticket_triage']['status'],'ready')
        return fields(s,turns[-1]['id'],turns[-1]['received_ms']),s

    def test_blind_multilingual_current_physical_danger(self):
        turn=msg("La batería está echando humo ahora. ¿Qué hago?")
        out,s=self.rate([turn],('request_company_action','current_hazard','physical_danger_now'))
        mid = turn['id']
        self.assertEqual(tt.verified_kind(s, mid), 'active_danger')
        self.assertEqual(out['business_priority'], 5)
        self.assertEqual(out['priority_safety'], 'active')
        self.assertEqual((out['priority_reason'], out['priority_action']), POLICY['danger'][1:])
        stale = fields(dict(s, triage_input_hash='changed'), mid, START)
        self.assertNotEqual(stale['priority_safety'], 'active')
        self.assertLess(stale['business_priority'], 5)
        notice = fields(dict(s, priority_code='test_notice'), mid, START)
        self.assertEqual(notice['priority_safety'], 'none')
        self.assertEqual((notice['business_priority'], notice['priority_reason'], notice['priority_action']),
                         POLICY['test_notice'])
        # A verified current hazard takes precedence over a marketing classification.
        for decision in ({}, dict(status='ready', key='k', mid=mid, kind='pure_promotion')):
            with self.subTest(decision=decision):
                out = fields(dict(s, priority_code='promotion', ad_input='k', ad_decision=decision), mid, START)
                self.assertEqual((out['business_priority'],out['priority_safety']), (5,'active'))
        override = dict(message_id=mid, priority=3, reason='人工核对')
        manual = fields(dict(s, priority_override=override), mid, START)
        self.assertEqual((manual['priority_source'], manual['business_priority'], manual['priority_reason']),
                         ('manual', 3, '人工核对'))
        self.assertEqual((manual['priority_safety'], manual['priority_automatic']), ('active', 5))

    def test_runner_holds_for_active_rating_unless_manually_downgraded(self):
        with patch.dict(os.environ, {}, clear=True), patch('dotenv.load_dotenv'):
            settings = Settings.from_env()
        reply = 'Could you tell me the model number so I can find the correct manual?'
        raw = json.dumps({'status_label': 'AI-Draft-Ready', 'draft_reply': reply})
        provider = SimpleNamespace(provider_name='fake', supports_images=False, generate_with_tools=AsyncMock(
            return_value=LLMGenerationResult(raw, 'fake', 'fixture', [], [])))
        runner = AfterSalesAgentRunner(settings, provider=provider)
        thread = {'thread_id': 't', 'turns': [{'id': 'm', 'role': 'customer', 'body': 'Where can I find the manual?'}]}
        for source, rank, hold in (('automatic', 5, True), ('manual', 5, True), ('manual', 3, False)):
            rating = dict(priority_safety='active', priority_source=source, business_priority=rank,
                          priority_reason='人工核对' if source == 'manual' else POLICY['danger'][1])
            with self.subTest(source=source, rank=rank), \
                 patch('app.mail_sync.archive_path', return_value=self.store.path), \
                 patch('app.mail_priority.local_rating', return_value=rating) as lookup, \
                 patch('app.learning.retrieve', return_value=([], 0)), \
                 patch('app.agent_runner._cached_order_evidence', return_value={'status': 'not_needed', 'orders': []}):
                result = asyncio.run(runner.process_ticket(thread))
                lookup.assert_called_once_with(self.store.path, settings.support_email, 't', 'm')
                self.assertFalse(result['processing_error'])
                self.assertEqual(result['support_plan']['priority'], rank)
                self.assertEqual(result['draft_reply'], SAFETY_HOLDING_REPLIES['en'] if hold else reply)
                self.assertEqual(result['status_label'], 'AI-Escalation' if hold else 'AI-Draft-Ready')

    def test_previous_unsuccessful_attempt_current_return_choice(self):
        a=msg('I tested it on two independent sources and neither restored the sound.')
        b=msg("Je dois décider si je le renvoie.",1)
        out,_=self.rate([a,b],('decide_keep_or_return','attempt_failed','return_decision_pending'),[1,0,1])
        self.assertEqual(out['business_priority'],4)

    def test_authority_for_clock_remains_local(self):
        turn=msg('Ist die Garantie für diesen Defekt noch gültig?')
        out,s=self.rate([turn],('ask_information','warranty_window','information_only'))
        self.assertLess(out['business_priority'],4)
        self.assertEqual(fields(s,turn['id'],START+73*HOUR)['business_priority'],5)

    def test_expiring_right_and_overdue_company_action(self):
        turn=msg('Mon droit de retour expire demain et je ne peux pas déposer ma demande.')
        out,_=self.rate([turn],('request_company_action','warranty_window','claim_window_at_risk'))
        self.assertEqual(out['business_priority'],4)
        b=msg('Votre délai est déjà dépassé. Où en est ma demande ?',2)
        out,_=self.rate([turn,b],('ask_information','commitment_missed','waiting_for_company'))
        self.assertEqual(out['business_priority'],4)

    def test_wholesale_buyer_protected_even_if_semantic_provider_inverts_roles(self):
        for text in ('We would like to buy your systems in bulk.', 'Nous souhaitons acheter vos produits.'):
            with self.subTest(text=text):
                turn=msg(text)
                rows=tt.source_rows({'turns':[turn]})
                raw={k:{'value':v,'turn':0,'quote':text} for k,v in
                     [('goal','sell_to_company'),('fact','seller_offer'),('impact','no_customer_request')]}
                self.assertNotEqual(tt.classification(tt.verified(json.dumps(raw),rows)),'outbound_pitch')

    def test_unanchored_optional_stage_and_wrapped_quote(self):
        turn=msg("I already tried the reset. Nothing\nhas changed.")
        rows=tt.source_rows({'turns':[turn]})
        doc={k:{'value':v,'turn':0,'quote':q} for k,v,q in [
            ('goal','restore_core_function','tried the reset'),('fact','attempt_failed','tried the reset'),
            ('impact','core_use_blocked','Nothing has changed.'),('stage','technical_attempt_failed','no supporting excerpt')]}
        record=tt.verified(json.dumps(doc),rows)
        self.assertEqual(record['stage'],{'value':'unknown'})
        ref=record['impact'];start=ref['offset']
        self.assertEqual(rows[0]['text'][start:start+ref['length']],"Nothing\nhas changed.")
        self.assertEqual(tt.classification(record),'failed_action')

    def test_no_aging_for_verified_sales_pitch(self):
        turn=msg('Siamo produttori, proponiamo servizi pubblicitari e vi inviamo le nostre tariffe.')
        out,s=self.rate([turn],('sell_to_company','seller_offer','no_customer_request'))
        self.assertGreater(out['business_priority'],1)
        s['ad_decision']=dict(mid=turn['id'],key=s['ad_input'],kind='pure_promotion',status='ready')
        self.assertEqual(fields(s,turn['id'],START+241*HOUR)['business_priority'],1)

    def test_previous_schema_ready_mark_reopens_for_same_message(self):
        a=msg('Pouvez-vous examiner la situation ?')
        self.save(a)
        with self.store.connection() as db:
            s=self.summary()
            s.update(priority_version=6,triage_input_hash='former',ticket_triage={
                'status':'ready','schema':2,'input_hash':'former','mid':a['id']})
            db.execute('UPDATE mail_threads SET summary=?',(json.dumps(s),))
        self.assertEqual(self.store.backfill_priorities(limit=1),1)
        self.assertIsNotNone(worker.claim(self.store,0))

    def test_conflicting_delivery_reports_bound_to_current_exchange(self):
        last=msg("No, I haven't received it. Can you investigate?",2)
        status=msg('The carrier marked this parcel delivered.',1,'support')
        out,_=self.rate([status,last],('request_company_action','delivery_marked_complete','recipient_reports_nonreceipt'),[1,0,1])
        self.assertEqual(out['business_priority'],4)
        separate=msg('My other parcel has not arrived.',2.1)
        out,_=self.rate([status,separate],('request_company_action','delivery_marked_complete','recipient_reports_nonreceipt'),[1,0,1])
        self.assertLess(out['business_priority'],4)
        other=msg("I want to discuss my other order.",1.1)
        again=msg("I still haven't received that parcel.",3)
        out,_=self.rate([status,other,again],('request_company_action','delivery_marked_complete','recipient_reports_nonreceipt'),[2,0,2])
        self.assertLess(out['business_priority'],4)

    def test_redacted_amazon_orders_still_distinguish_shipments(self):
        status = msg('The carrier marked order 112-1234567-1234567 delivered.', 0, 'support')
        for order, same in (('112-1234567-1234567', True), ('112-7654321-7654321', False)):
            with self.subTest(order=order):
                last = msg(f'I have not received order {order}. Can you investigate?', 1)
                rows = tt.source_rows({'turns': [status, last]})
                self.assertEqual(tt.distinct_shipments(*rows), not same)
                _, summary = self.rate([status, last], ('request_company_action', 'delivery_marked_complete',
                                                       'recipient_reports_nonreceipt'), [1, 0, 1])
                triage = summary['ticket_triage']
                self.assertIs(triage['evidence']['fact']['same_exchange'], same)
                self.assertEqual(triage['kind'] == 'delivery_dispute', same)

    def test_current_stage_can_verify_failed_steps_independently(self):
        a=msg('I performed every step you sent. The unit still cannot produce sound.')
        rows=tt.source_rows({'turns':[a]})
        raw={k:dict(value=v,turn=0,quote=q) for k,v,q in [
            ('goal','request_company_action','still cannot produce sound'),('fact','fault_cause','cannot produce sound'),
            ('impact','core_use_blocked','still cannot produce sound'),('stage','technical_attempt_failed','performed every step you sent')]}
        self.assertEqual(tt.classification(tt.verified(json.dumps(raw),rows)),'failed_action')

    def test_requested_documents_without_a_missed_promise(self):
        evidence={k:{'value':v} for k,v in [('goal','request_company_action'),('fact','company_action_status'),
                    ('impact','waiting_for_company'),('stage','enduring_material_delay')]}
        self.assertEqual(tt.classification(evidence),'company_action')

    def test_supply_company_can_request_our_quote(self):
        a=msg('We manufacture speakers. Could you send us a quotation for your standard package?')
        out,s=self.rate([a],('sell_to_company','seller_offer','no_customer_request'))
        self.assertGreaterEqual(out['business_priority'],2)
        self.assertEqual(fields(s,a['id'],START+241*HOUR)['business_priority'],5)

    def test_prolonged_material_loss_and_generic_label_chase_differ(self):
        base={'goal':{'value':'request_company_action'},'impact':{'value':'waiting_for_company'},
              'stage':{'value':'enduring_material_delay'}}
        self.assertEqual(tt.classification({**base,'fact':{'value':'missing_item'}}),'missed_commitment')
        self.assertEqual(tt.classification({**base,'fact':{'value':'company_action_status'}}),'company_action')
