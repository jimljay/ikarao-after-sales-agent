import asyncio
import json
import zlib
import time
import unittest
from unittest.mock import AsyncMock,patch

import test_api
import test_workbench
from app import main,mail_disposition,review_routes
from app.mail_archive import MailArchive
from app.mail_sync import store


def view(mid,ts=None):
    return {'thread_id':'t1','latest_rfc_id':'<t1@example.test>','subject':'Speaker question',
            'turns':[{'sender':'buyer@example.test','id':mid,'body':'My speaker sounds distorted.',
                      'received_ms':ts or int(time.time()*1000),'role':'customer'}]}

def mirror(s,v):
    s.save(v,{'subject':v['subject'],'sender':'buyer@example.test','customer':'buyer@example.test',
              'latest_customer_message_id':v['turns'][-1]['id'],'reply_state':'pending'},['buyer@example.test'])


class MessageDisposition(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready

    def change(self,mid,action,revision=None):
        payload={'action':action}
        if revision is not None:payload['revision']=revision
        return self.client.put('/review/threads/t1/messages/'+mid+'/disposition',headers=test_api.HEADERS,json=payload)

    def test_mark_undo_resync_and_later_customer_mail_are_message_scoped(self):
        s=store();ts=int(time.time()*1000);first=view('m-t1',ts);mirror(s,first)
        r=self.change('m-t1','no_reply',0);self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.change('m-t1','no_reply',0).json(),r.json())
        self.assertEqual(s.search('pending')['total'],0)
        self.assertEqual(s.search('no_reply')['total'],1)
        self.assertEqual(s.get('t1')['reply_state'],'no_reply')
        mirror(s,first)
        self.assertEqual(s.search('pending')['total'],0)
        with patch.object(review_routes,'start_selected_job') as start:
            reply=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
            self.assertEqual(reply.json()['status'],'no_reply');start.assert_not_called()
        self.assertEqual(asyncio.run(main.handle_thread('t1'))['reason'],'no_reply')
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.change('m-t1','undo',0).status_code,409)
        self.assertEqual(self.change('m-t1','undo',1).status_code,200)
        self.assertEqual(s.search('pending')['total'],1)
        self.assertEqual(self.change('m-t1','no_reply',2).status_code,200)
        later=view('message-two',ts+10);mirror(s,later);mirror(s,first)
        self.assertEqual(s.search('pending')['threads'][0]['latest_customer_message_id'],'message-two')
        self.assertEqual(s.search('no_reply')['threads'][0]['disposition']['message_id'],'m-t1')
        self.assertEqual(self.change('m-t1','undo',3).status_code,200)
        self.assertEqual(s.search('pending')['total'],1)
        self.assertEqual(self.client.get('/review/threads/t1/dispositions',headers=test_api.HEADERS).json()['events'][0]['action'],'undo')
        self.assertEqual(MailArchive(s.path,'other@example.test').search('no_reply')['total'],0)
        self.assertEqual(self.client.put('/review/threads/t1/messages/m-t1/disposition',json={'action':'no_reply'}).status_code,401)
        self.assertFalse(self.gmail.created)

    def test_mark_rejects_newer_live_customer_message_before_mirror_sync(self):
        s = store()
        ts = int(time.time() * 1000)
        first = view('m-t1', ts)
        mirror(s, first)
        newer = view('m-newer', ts + 1)
        self.gmail.read_review_thread.return_value = {**newer, 'turns': first['turns'] + newer['turns']}

        response = self.change('m-t1', 'no_reply', 0)

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.headers['X-Reply-State'], 'newer_customer_message')
        self.gmail.read_review_thread.assert_called_once_with('t1')
        self.assertEqual(s.get('t1', include_state=True)['reply_state'], 'pending')
        self.assertEqual(s.search('no_reply')['total'], 0)
        self.assertEqual(mail_disposition.audit(s, 't1'), [])

    def test_late_mirror_cannot_replace_raw_or_displayed_message(self):
        s=store()
        ts=int(time.time()*1000)
        for mid,ms,hid in [('old',ts,42),('new',ts+1,43),('old',ts,42)]:
            s.save(view(mid,ms),{'reply_state':'pending','latest_customer_message_id':mid},[],
                   {'id':'t1','historyId':str(hid),'messages':[{'id':mid}]})
        with s.connection() as db:
            raw=db.execute('SELECT value FROM mail_raw WHERE mailbox=? AND id=?',(s.mailbox,'t1')).fetchone()
        self.assertEqual(json.loads(zlib.decompress(raw[0]))['messages'][0]['id'],'new')
        self.assertEqual(s.get('t1')['turns'][0]['id'],'new')

    def test_mark_completes_only_matching_workbench_jobs_and_keeps_other_mailboxes(self):
        s=store();mirror(s,view('m-t1'))
        jobs=[self.ops.enqueue('workbench_prepare',{'mailbox':box,'thread_id':'t1','message_id':mid})[0]
              for box,mid in [(s.mailbox,'m-t1'),(s.mailbox,'later'),('other@example.test','m-t1')]]
        self.assertEqual(self.change('m-t1','no_reply',0).status_code,200)
        status=[self.ops.get('job:'+j['id'])['status'] for j in jobs]
        self.assertEqual(status,['completed','queued','queued'])
        history=self.client.get('/review/history/t1',headers=test_api.HEADERS)
        self.assertEqual(history.json()['disposition_events'][0]['action'],'no_reply')

    def test_concurrent_saved_draft_lookup_respects_new_no_reply_decision(self):
        s=store();v=view('m-t1');mirror(s,v)
        async def mark_during_lookup(*args):
            await asyncio.to_thread(mail_disposition.set_status,s,v,'m-t1',True,{'name':'A','id':'staff'},0)
            return self.data
        with patch.object(review_routes,'gmail',side_effect=mark_during_lookup),patch.object(
                review_routes,'draft_details',AsyncMock(return_value=self.data)),patch.object(review_routes,'start_selected_job') as start:
            result=asyncio.run(review_routes.prepare_reply('t1',review_routes.AutoDraftConsent(confirmed=True)))
        self.assertEqual(result['status'],'no_reply');start.assert_not_called()

    def test_enabled_batch_skips_only_marked_inbound_and_drafts_the_next_message(self):
        s=store();state=self.ops.configure_auto_scan(s.mailbox,True,60,3)
        payload={'thread_ids':['t1'],'dry_run':False,'auto_generation':state['generation'],
                 'received_after_ms':state['received_after_ms']}
        ctx=self.gmail.contexts['t1']
        ctx['latest_received_ms']=state['received_after_ms']+1
        mirror(s,view(ctx['latest_message_id'],ctx['latest_received_ms']))
        self.assertEqual(self.change(ctx['latest_message_id'],'no_reply',0).status_code,200)
        first=asyncio.run(main.scan_unprocessed_inbox(payload))
        self.assertEqual(first['results'][0]['reason'],'no_reply')
        self.runner.process_ticket.assert_not_called()
        ctx.update(latest_message_id='m-new',rfc_message_id='<new@example.test>',latest_received_ms=ctx['latest_received_ms']+1)
        mirror(s,view(ctx['latest_message_id'],ctx['latest_received_ms']))
        second=asyncio.run(main.scan_unprocessed_inbox(payload))
        self.assertEqual(second['succeeded'],1,second)
        self.assertEqual(len(self.gmail.created),1)
        self.assertEqual(self.gmail.created[0]['rfc_message_id'],'<new@example.test>')
        self.gmail.send_review_draft.assert_not_called()

    def test_mark_while_model_is_running_suppresses_late_gmail_write(self):
        s=store();v=view('m-t1');mirror(s,v)
        original=self.runner.process_ticket.return_value
        async def check():
            started=asyncio.Event();release=asyncio.Event()
            async def delayed(_):
                started.set();await release.wait();return original
            self.runner.process_ticket.side_effect=delayed
            task=asyncio.create_task(main.handle_thread('t1'))
            await started.wait()
            async with main.draft_create_lock('t1'):
                await asyncio.to_thread(mail_disposition.set_status,s,v,'m-t1',True,{'id':'staff','name':'Agent'},0)
            release.set()
            self.assertEqual((await task)['reason'],'no_reply')
        asyncio.run(check())
        self.assertEqual(self.gmail.created,[])

    def test_finished_background_file_status_is_available_on_reopen_without_changing_text(self):
        from app.document_reading import ENGINE
        reading={'message_id':'m','index':1,'filename':'slow.pdf','status':'pending'}
        review_routes.archive().event('t1','r1','generated',{'attachment_readings':[reading]})
        review_routes.archive().save_thread(self.data)
        store().save_message_reading('t1',ENGINE,{**reading,'status':'read','text':'Internal OCR text','pages':2,'pages_read':2})
        reopened=self.client.get('/review/drafts/r1',headers=test_api.HEADERS)
        self.assertEqual(reopened.status_code,200,reopened.text)
        draft=reopened.json();self.assertEqual(draft['body'],self.data['body'])
        self.assertEqual(draft['draft_attachment_readings'][0]['status'],'pending')
        report=draft['attachment_readings'][0]
        self.assertEqual(report['status'],'read');self.assertFalse(report['used_for_draft']);self.assertNotIn('text',report)
        detail=self.client.get('/review/history/t1',headers=test_api.HEADERS).json()
        self.assertEqual(detail['attachment_readings'][0],report)
        self.gmail.update_review_draft.assert_not_called()
