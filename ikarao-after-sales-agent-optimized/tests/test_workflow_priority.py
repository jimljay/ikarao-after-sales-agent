"""Current action, semantic evidence, clocks and corrections go through the normal mirror."""
import json
import unittest
from app import ticket_triage as tt, ticket_triage_worker as worker
from app.mail_priority import fields
from test_inbox_priority_language_v3 import msg,START,HOUR
import test_ticket_triage as fixtures
from test_ticket_triage import Model

class WorkflowPriority(unittest.TestCase):
    setUp=fixtures.TicketTriage.setUp
    save=fixtures.TicketTriage.save
    summary=fixtures.TicketTriage.summary
    run_worker=fixtures.TicketTriage.run_worker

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
        self.assertEqual(out['business_priority'],5)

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
