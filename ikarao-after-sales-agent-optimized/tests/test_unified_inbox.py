"""Aggregate reads and real-mailbox follow-through. All data and transports are synthetic."""
import json
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_mailboxes_backend as mb_test
from app import mailboxes, mail_disposition, mail_sync, unified_inbox
from app.mail_archive import MailArchive, CUTOFF_MS


class UnifiedInbox(unittest.TestCase):
    for name in ('setUp','ready','tearDown','login','start','add','h','change'):
        locals()[name]=getattr(mb_test.Mailboxes,name)
    route='/review/mailboxes/unified'

    def boxes(self):
        self.add()
        r=self.admin.get('/review/mailboxes').json()
        self.assertTrue(r['unified_inbox'])
        self.change(member_ids=[self.uid])
        return self.first,self.second

    def seed(self,box,tid,ms,state='pending',agent=False,tail=0):
        mirror=MailArchive(mail_sync.archive_path(),box['email'])
        turns=[{'id':'incoming','sender':'customer@example.test','received_ms':ms}]
        if tail:turns.append({'id':'support','received_ms':tail,'is_support':True})
        view=dict(thread_id=tid,subject='Ticket '+tid,turns=turns)
        meta=dict(latest_customer_message_id='incoming',reply_state=state,subject=view['subject'],
                  has_agent_draft=agent,customer='customer@example.test')
        mirror.save(view,meta,[])
        return mirror,view

    def page(self,actor=None,**params):
        r=(actor or self.admin).get(self.route,params=params)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def test_global_keyset_not_latest_activity_same_ids_ties_and_cursor_scope(self):
        a,b=self.boxes()
        self.seed(a,'dup',CUTOFF_MS+2)
        self.seed(b,'dup',CUTOFF_MS+3)
        self.seed(a,'z',CUTOFF_MS+1,tail=CUTOFF_MS+5000)
        self.seed(b,'tied',CUTOFF_MS+2)
        self.seed(a,'old',CUTOFF_MS-500)
        self.seed(b,'done',CUTOFF_MS+5,'replied')
        first=self.page(limit=1)
        self.assertEqual(first['total'],4)
        self.assertEqual(first['threads'][0]['mailbox_id'],b['id'])
        self.assertEqual(first['threads'][0]['mailbox_revision'],b['revision'])
        for sort in ('newest','oldest','waiting'):
            all_rows=self.page(sort=sort)['threads']
            out=[];cursor=''
            while True:
                p=self.page(limit=1,page_token=cursor,sort=sort)
                out+=p['threads'];cursor=p['next_page_token']
                if not cursor:break
                self.assertLess(len(out),6)
            self.assertEqual(out,all_rows)
            values=[r['customer_received_ms'] for r in out]
            self.assertEqual(values,sorted(values,reverse=sort=='newest'))
            self.assertEqual(len({(r['mailbox_id'],r['thread_id']) for r in out}),4)
        for change in ({'sort':'oldest'},{'q':'dup'},{'source':a['id']},{'state':'replied'}):
            self.assertEqual(self.admin.get(self.route,params=dict(page_token=first['next_page_token'],**change)).status_code,409)
        self.assertEqual(self.admin.get(self.route,params={'page_token':'not-a-cursor'}).status_code,422)
        self.remote.send.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_notice_arrival_even_when_excluded_from_customer_profiles(self):
        a,_=self.boxes()
        db,view=self.seed(a,'bill',CUTOFF_MS+3,'notice',tail=CUTOFF_MS+20)
        view['turns'][0]['profile_eligible']=False
        db.save(view,dict(reply_state='notice',subject='Weekly statement'),[])
        self.assertEqual(self.page(state='notice')['threads'][0]['customer_received_ms'],CUTOFF_MS+3)
        self.assertEqual(self.page()['total'],0)

    def test_sources_include_probe_state_and_deadline_without_cursors(self):
        a,b=self.boxes()
        self.seed(a,'a',CUTOFF_MS+1)
        mirror,_=self.seed(b,'b',CUTOFF_MS+2)
        mirror.update_state(error='BrokenPipeError',auto_recovering=True,next_sync=123456,token='private')
        sources={row['id']:row['sync'] for row in self.page()['sources']}
        self.assertEqual((sources[a['id']]['auto_recovering'],sources[a['id']]['next_sync']),(False,None))
        self.assertEqual((sources[b['id']]['auto_recovering'],sources[b['id']]['next_sync']),(True,123456))
        self.assertNotIn('token',sources[b['id']])

    @patch.dict('os.environ', {'MAIL_SYNC_ENABLED':'true'})
    def test_sources_use_same_retry_gate_as_mailbox_health(self):
        a,b=self.boxes()
        self.seed(a,'a',CUTOFF_MS+1)
        mirror,_=self.seed(b,'b',CUTOFF_MS+2)
        for error,probe,paused,delay,expected,category in [
                ('TimeoutError',False,False,60,False,'sync_failed'),
                ('TimeoutError',True,False,900,True,'sync_failed'),
                ('gmail_rate_limited',False,True,120,False,'retries_exhausted'),
                ('gmail_rate_limited',False,True,0,True,'retries_exhausted')]:
            mirror.update_state(error=error,failure_count=4 if probe or paused else 1,auto_recovering=probe,
                                sync_paused=paused,next_sync=time.time()+delay)
            sync=next(row['sync'] for row in self.page()['sources'] if row['id']==b['id'])
            health=self.admin.get('/review/automation',headers=self.h(b)).json()['health']
            for snapshot in (sync,health):
                self.assertEqual((snapshot['can_retry'],snapshot['sync_error']),(expected,category))

    def test_counts_filters_and_zero_pending_is_distinct_from_empty(self):
        a,b=self.boxes()
        self.seed(a,'draft',CUTOFF_MS+100,agent=True)
        self.seed(a,'needs',CUTOFF_MS+200)
        self.seed(b,'notice',CUTOFF_MS+99,'notice')
        self.seed(b,'previous',CUTOFF_MS-99)
        self.assertEqual(self.page(source=b['id'])['total'],0)
        data=self.page(state='all',source=b['id'],scope='archive')
        self.assertEqual(data['total'],2)
        self.assertEqual(data['sources'][0]['sync']['recent_threads'],1)
        self.assertEqual(data['sources'][0]['sync']['pending_recent'],0)
        self.assertEqual(self.page(q='draft',draft_filter='ready')['total'],1)
        self.assertEqual(self.page(draft_filter='attention')['total'],1)
        self.assertEqual(self.page(state='notice',scope='archive')['threads'][0]['thread_id'],'notice')
        self.assertEqual(self.admin.get(self.route,params={'state':'notice','draft_filter':'ready'}).status_code,422)

    def test_unknown_time_sorts_last_and_legacy_shared_ids_do_not_leak_time(self):
        a,b=self.boxes()
        ma,_=self.seed(a,'dup',CUTOFF_MS+3)
        self.seed(b,'dup',CUTOFF_MS+1)
        ma.save(dict(thread_id='sent-only',subject='outbound',turns=[
            dict(id='m',sender=a['email'],is_support=True,received_ms=CUTOFF_MS+20)]),
            dict(reply_state='notice',subject='outbound'),[])
        with ma.connection() as db:
            db.execute("UPDATE mail_threads SET summary=json_remove(summary,'$.latest_customer_ms')")
        for sort in ('newest','oldest'):
            rows=self.page(state='all',scope='archive',sort=sort)['threads']
            self.assertIsNone(rows[-1]['customer_received_ms'])
            times={r['mailbox_id']:r['customer_received_ms'] for r in rows[:-1]}
            self.assertEqual(times,{a['id']:CUTOFF_MS+3,b['id']:CUTOFF_MS+1})

    def test_no_reply_history_message_and_second_box_are_not_lost(self):
        a,b=self.boxes()
        for box in (a,b):
            m,view=self.seed(box,'dup',CUTOFF_MS+10)
            mail_disposition.set_status(m,view,'incoming',True,{'name':'staff','id':'qa'})
            view['turns'].append(dict(id='second',sender='customer@example.test',received_ms=CUTOFF_MS+11))
            m.save(view,dict(latest_customer_message_id='second',reply_state='pending',subject='again'),[])
            mail_disposition.set_status(m,view,'second',True,{'name':'staff','id':'qa'})
        data=self.page(state='no_reply',scope='archive')
        self.assertEqual(data['total'],4)
        self.assertEqual(len({(v['mailbox_id'],v['thread_id'],v['disposition']['message_id']) for v in data['threads']}),4)
        self.assertEqual(data['threads'][0]['customer_received_ms'],CUTOFF_MS+11)

    def test_revocation_hides_source_and_invalidates_old_page_and_write(self):
        a,b=self.boxes()
        self.seed(a,'dup',CUTOFF_MS)
        self.seed(b,'dup',CUTOFF_MS+1)
        first=self.page(self.staff,limit=1)
        row=first['threads'][0]
        headers={'X-Mailbox-Id':row['mailbox_id'],'X-Mailbox-Revision':str(row['mailbox_revision'])}
        self.change(member_ids=[])
        self.assertEqual(self.staff.get(self.route,params={'source':b['id']}).status_code,403)
        self.assertEqual(self.page(self.staff)['total'],1)
        self.assertEqual(self.staff.get(self.route,params={'page_token':first['next_page_token']}).status_code,409)
        self.assertEqual(self.staff.post('/review/drafts/r1/send',headers=headers,json=dict(token='0'*32,confirmed=True)).status_code,403)
        self.remote.send.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_access_rechecked_after_read_and_one_unusable_source_is_partial(self):
        a,b=self.boxes()
        self.seed(a,'dup',CUTOFF_MS)
        self.seed(b,'dup',CUTOFF_MS)
        original=unified_inbox.rows_for_box
        def partial(db,archive,box,*rest):
            if box['id']==b['id']:raise sqlite3.DatabaseError()
            return original(db,archive,box,*rest)
        with patch.object(unified_inbox,'rows_for_box',side_effect=partial):
            data=self.page()
            self.assertTrue(data['partial'])
            self.assertEqual((data['total'],data['unavailable_count']),(1,1))
            self.assertEqual(self.admin.get(self.route,params={'source':b['id']}).status_code,503)
        self.seed(a,'third',CUTOFF_MS+2)
        with patch.object(unified_inbox,'rows_for_box',side_effect=partial):
            token=self.page(limit=1)['next_page_token']
            self.assertTrue(token)
        self.assertEqual(self.admin.get(self.route,params={'page_token':token}).status_code,409)
        once=[]
        def revoke(*args):
            if not once:
                once.append(1)
                self.change(member_ids=[])
            return original(*args)
        with patch.object(unified_inbox,'rows_for_box',side_effect=revoke):
            self.assertEqual(self.staff.get(self.route).status_code,409)
