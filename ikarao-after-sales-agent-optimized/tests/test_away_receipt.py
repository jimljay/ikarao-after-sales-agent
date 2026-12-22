"""Synthetic messages only. Never connect to a mailbox or generate/send a real draft."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch
from app import inbound_drafts, mail_priority, mail_sync, main, review_routes
from app.away_receipt import receipt
from app.email_parser import should_skip_message
import test_inbound_drafts as draft_fixtures
from test_stability_backend import raw

BODY="I am currently out of the office. I will reply when I return."
TITLE="Auto reply: Product guide"
def message(title=TITLE,body=BODY):
    t=raw('t1',body)
    h=t['messages'][0]['payload']['headers']
    next(x for x in h if x['name']=='Subject')['value']=title
    t['messages'][0]['internalDate']=str(int(time.time()*1000)+5000)
    return t

class PassiveReceipt(unittest.TestCase):
    def test_positive_negative_boundaries(self):
        for title,body in [(TITLE,BODY),('Autoreply: Delivery','I am out of the office. I will reply upon my return.'),
                           ('Auto reply: Hello','I am out of the office until January 3.'),
                           ('Automatic reply: Hello','We received your message. We will reply as soon as possible.'),
                           ('自动回复：邮件','我正在休假。回来后会回复。'),('Abwesenheitsnotiz','Ich bin derzeit nicht im Büro.'),
                           ('Réponse automatique: suivi','Je suis actuellement absent du bureau. Je vous répondrai à mon retour.')]:
            with self.subTest(title=title):self.assertTrue(receipt(dict(subject=title,body=body)))
        for title,body in [(TITLE,BODY+' The speaker shocked me.'),(TITLE,BODY+' Please stop the delivery.'),
                           (TITLE,'The device will not charge.'),('Fwd: '+TITLE,BODY),('Re: Automatic reply: refund',BODY),
                           (TITLE,'Please see the message below.\n> '+BODY),(TITLE,BODY+'\nForwarded message: Refund needed'),
                           ('Return my order',BODY),('Auto reply: Please stop my delivery',BODY),('Auto reply: My device is smoking',BODY),(TITLE,''),(TITLE,BODY+' Where is my order?')]:
            with self.subTest(title=title,body=body):self.assertFalse(receipt(dict(subject=title,body=body)))
        self.assertFalse(receipt(dict(subject=TITLE,body=BODY,attachments=[{'filename':'evidence.png'}])))
        self.assertFalse(receipt(dict(subject=TITLE,body=BODY,truncated=True)))
        for title in ['Re: Automatic reply: order', 'Fwd: Out of office']:
            self.assertFalse(should_skip_message({'from':'qa@example.test','subject':title},'store@example.test')[0])

class ReceiptPaths(unittest.TestCase):
    setUp=draft_fixtures.InboundDrafts.setUp
    tearDown=draft_fixtures.InboundDrafts.tearDown
    ready=draft_fixtures.InboundDrafts.ready
    def publish(self,t):
        self.remote.service.users().threads().get().execute.return_value=t
        view,summary,people=mail_sync.parse_raw(self.remote,t)
        self.archive.save(view,summary,people,t)
        return view,summary
    def row(self):
        with self.archive.connection() as db:
            return json.loads(db.execute("select summary from mail_threads where id='t1'").fetchone()[0])
    def test_no_new_draft_at_ingest_open_or_worker(self):
        self.publish(message())
        s=self.row()
        self.assertEqual(s['priority_code'],'away_receipt')
        self.assertEqual(mail_priority.fields(s,'mt1',time.time()*1000+600*3600000)['business_priority'],1)
        self.archive.update_state(inbound_arrivals=[('t1','mt1')])
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)
        opened=asyncio.run(review_routes.prepare_reply('t1',review_routes.PrepareSelected(confirmed=True,message_id='mt1')))
        self.assertEqual((opened['status'],opened['reason'],opened['job_id']),('paused','away_receipt',None))
        for kw in [{},{'workbench_prepare':True,'expected_message_id':'mt1'}]:
            result=asyncio.run(main.handle_thread('t1',**kw))
            self.assertEqual(result['reason'],'away_receipt')
        self.assertFalse(self.ops.jobs());self.assertFalse(self.gmail.created)
        self.runner.process_ticket.assert_not_called()
    def test_confirmed_existing_notice_is_one_and_stays_out_of_pending(self):
        self.publish(message('Automatic reply: Product guide'))
        s=self.row()
        self.assertEqual((s['reply_state'],mail_priority.fields(s,'mt1')['business_priority']),('notice',1))

    def test_earlier_support_promise_prevents_standalone_demotion(self):
        from app.away_receipt import standalone
        turns=[{'id':'old','is_support':True,'body':'We will investigate the lost package.'},
               {'id':'new','subject':TITLE,'body':BODY}]
        self.assertFalse(standalone({'turns':turns},'new'))

    def test_retain_existing_edited_draft(self):
        self.publish(message())
        async def existing():return {'id':'kept','body':'locally edited'}
        with patch.object(review_routes,'draft_lookup',side_effect=lambda *a:asyncio.create_task(existing())),patch.object(review_routes,'draft_details',return_value={'id':'kept','reply_body':'locally edited'}):
            result=asyncio.run(review_routes.prepare_reply('t1',review_routes.PrepareSelected(confirmed=True,message_id='mt1')))
        self.assertEqual(result,{'status':'ready','draft':{'id':'kept','reply_body':'locally edited'}})
        self.assertFalse(self.gmail.created);self.runner.process_ticket.assert_not_called()

    def test_another_recipient_away_does_not_replace_customer_or_draft_target(self):
        from app.selected_inbound import pending_selection
        t=message()
        original=raw('first','I received an electric shock. The device is smoking.')['messages'][0]
        original['internalDate']=str(int(t['messages'][0]['internalDate'])-10000)
        original_from=next(h['value'] for h in original['payload']['headers'] if h['name'].lower()=='from')
        for header in t['messages'][0]['payload']['headers']:
            if header['name'].lower()=='from':
                header['value']='another-recipient@example.test'
        self.publish({**t,'messages':[original]})
        before=self.row()
        self.publish({**t,'messages':[original,*t['messages']]})
        after=self.row()
        self.assertEqual(after['latest_customer_message_id'],original['id'])
        self.assertEqual(after['customer'],original_from)
        self.assertEqual(after['priority_waiting_ms'],before['priority_waiting_ms'])
        self.assertEqual(mail_priority.fields(after,original['id'])['business_priority'],5)
        view=self.archive.get('t1',include_state=True)
        selected=pending_selection(view,self.settings.support_email,'t1',original['id'])
        self.assertEqual(selected['selected_message']['sender'],original_from)
        self.archive.update_state(inbound_arrivals=[('t1',t['messages'][0]['id'])])
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),0)

    def test_prior_unanswered_request_keeps_its_id_and_score(self):
        t=message();older=raw('earlier','I was shocked by the speaker and it is smoking.')['messages'][0]
        older['internalDate']=str(int(t['messages'][0]['internalDate'])-7000)
        t['messages'].insert(0,older)
        view,summary=self.publish(t)
        self.assertEqual(summary['latest_customer_message_id'],'mearlier')
        self.assertEqual(mail_priority.fields(self.row(),'mearlier')['business_priority'],5)
        self.assertFalse(view['turns'][-1]['profile_eligible'])
    def test_old_mirror_upgrade_keeps_bound_manual_override_and_draft(self):
        self.publish(message())
        with self.archive.connection() as db:
            s=json.loads(db.execute("select summary from mail_threads where id='t1'").fetchone()[0])
            s.pop('away_receipt_checked');s.update(priority_code='routine',priority_waiting_ms=int(time.time()*1000)-128*3600000,has_agent_draft=True)
            s['priority_override']={'message_id':'mt1','priority':5,'reason':'staff','revision':'r'}
            db.execute("update mail_threads set summary=? where id='t1'",(json.dumps(s),))
        self.assertEqual(self.archive.backfill_priorities(),1)
        s=self.row();grade=mail_priority.fields(s,'mt1')
        self.assertEqual((grade['business_priority'],grade['priority_automatic'],grade['priority_wait_hours']),(5,1,None))
        self.assertTrue(s['has_agent_draft'])
        self.assertEqual(self.archive.backfill_priorities(),0)
    def test_same_subject_customer_urgency_and_new_draft_eligibility(self):
        self.publish(message(body=BODY+' The battery is smoking and I need help.'))
        self.assertEqual(mail_priority.fields(self.row(),'mt1')['business_priority'],5)
        self.archive.update_state(inbound_arrivals=[('t1','mt1')])
        self.assertEqual(inbound_drafts.dispatch(self.ops,self.state),1)
