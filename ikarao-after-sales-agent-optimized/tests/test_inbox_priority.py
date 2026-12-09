"""Local mirror and review evidence only, including identical IDs in distinct boxes."""
import json
import unittest
from unittest.mock import patch

import test_unified_inbox as fixture
from app import mailboxes, mail_sync, review_routes
from app.mail_archive import CUTOFF_MS, MailArchive
from app.review_archive import ReviewArchive


class InboxPriority(unittest.TestCase):
    for name in ('setUp','tearDown','ready','login','add','h','change','start',
                 'boxes','seed','page','route'):
        locals()[name] = getattr(fixture.UnifiedInbox,name)

    def record(self,box,tid,mid,level,action='generated'):
        if action in ('generated','edited') and mid=='incoming':
            url=f'/review/threads/{tid}/priority'
            h=self.h(box)
            current=self.admin.get(url,headers=h,params={'message_id':mid}).json()
            result=self.admin.put(url,headers=h,json=dict(message_id=mid,revision=current['priority_revision'],
                                                          priority=level,reason='Synthetic reviewed priority.'))
            self.assertEqual(result.status_code,200,result.text)
            return
        history=ReviewArchive(review_routes.history_path(mailboxes.base().operations_db_path,box['id']),box['email'])
        history.event(tid,'same-draft',action,dict(parent_message_id=mid,support_plan={'priority':level}))

    def test_rank_is_global_before_pagination_and_scoped_to_current_inbound(self):
        a,b=self.boxes()
        for i in range(115):
            self.seed(a,'mail-%03d'%i,CUTOFF_MS+1000+i)
        self.seed(a,'same',CUTOFF_MS+51)
        self.seed(b,'same',CUTOFF_MS+51)
        self.seed(b,'oldest-high',CUTOFF_MS+10)
        self.seed(b,'ungraded',CUTOFF_MS+9)
        self.record(a,'same','incoming',2)
        self.record(b,'same','incoming',5)
        self.record(b,'oldest-high','incoming',5)
        self.record(b,'ungraded','former-inbound',5)
        self.record(b,'ungraded','incoming',5,'generated_preview')
        urgent=self.page(sort='priority',limit=2)
        self.assertEqual(urgent['total'],119)
        self.assertEqual(urgent['unscored_total'],116)
        self.assertEqual([(r['mailbox_id'],r['id'],r['business_priority']) for r in urgent['threads']],
                         [(b['id'],'oldest-high',5),(b['id'],'same',5)])
        next_page=self.page(sort='priority',page_token=urgent['next_page_token'],limit=100)
        self.assertEqual([(r['id'],r['business_priority']) for r in next_page['threads'][:2]],
                         [('same',2),('ungraded',None)])
        last=self.page(sort='priority',page_token=next_page['next_page_token'])
        rows=urgent['threads']+next_page['threads']+last['threads']
        self.assertEqual(len({(r['mailbox_id'],r['id']) for r in rows}),119)
        self.assertEqual(self.page(sort='newest',limit=1)['threads'][0]['id'],'mail-114')
        self.assertEqual(self.page(sort='oldest',limit=1)['threads'][0]['id'],'ungraded')
        self.assertEqual(self.page(sort='priority',source=b['id'],q='same')['total'],1)
        self.assertEqual(self.admin.get(self.route,params={'sort':'oldest','page_token':urgent['next_page_token']}).status_code,409)
        self.record(b,'same','incoming',3,'edited')
        expired=self.admin.get(self.route,params={'sort':'priority','page_token':urgent['next_page_token']})
        self.assertEqual(expired.status_code,409)
        self.change(member_ids=[])
        self.assertEqual(self.page(self.staff,sort='priority',limit=1)['threads'][0]['business_priority'],2)
        self.runner.process_ticket.assert_not_called()

    def test_new_unopened_mail_uses_writer_rules_and_wait_starts_at_first_outstanding_turn(self):
        a,b=self.boxes()
        def incoming(mid,time,body,sender='customer@example.test'):
            return dict(id=mid,sender=sender,received_ms=CUTOFF_MS+time,body=body)
        def save(box,tid,turns):
            archive=MailArchive(mail_sync.archive_path(),box['email'])
            archive.save({'thread_id':tid,'subject':'Help','turns':turns},
                         {'reply_state':'pending','latest_customer_message_id':turns[-1]['id']},[])
            return archive
        danger='The battery started smoking and caught fire.'
        save(a,'first',[incoming('m1',1,'Please help me.'),incoming('m2',15,danger)])
        save(b,'second',[incoming('m3',9,danger)])
        save(b,'new-person',[incoming('prior',3,danger,'old@example.test'),incoming('current',20,'Thank you very much.')])
        results=self.page(sort='priority')['threads']
        self.assertEqual([r['id'] for r in results],['first','second','new-person'])
        self.assertEqual([r['business_priority'] for r in results],[5,5,2])
        self.assertEqual(self.page(sort='newest')['threads'][0]['id'],'new-person')
        self.assertEqual(self.page(sort='priority')['unscored_total'],0)
        self.runner.process_ticket.assert_not_called()

    def test_legacy_backfill_uses_mirror_and_does_not_overwrite_a_concurrent_save(self):
        a,_=self.boxes()
        archive,view=self.seed(a,'legacy',CUTOFF_MS+1)
        view['turns'][0]['body']='The battery started smoking and caught fire.'
        meta=dict(reply_state='pending',latest_customer_message_id='incoming')
        archive.save(view,meta,[])
        def erase_projection():
            with archive.connection() as db:
                db.execute("""UPDATE mail_threads SET summary=json_remove(summary,'$.priority_version',
                              '$.business_priority','$.priority_message_id','$.priority_code') WHERE id='legacy'""")
        erase_projection()
        self.assertEqual(self.page(sort='priority')['threads'][0]['business_priority'],5)
        self.assertEqual(archive.backfill_priorities(limit=1),0)
        self.assertEqual(self.page(sort='priority')['threads'][0]['business_priority'],5)
        erase_projection()
        from app.mail_priority import projection
        def change(view,summary,mailbox):
            with archive.connection() as db:
                db.execute("UPDATE mail_threads SET summary=json_set(summary,'$.updated_by','other') WHERE id='legacy'")
            return projection(view,summary,mailbox)
        with patch('app.mail_priority.projection',side_effect=change):
            self.assertEqual(archive.backfill_priorities(),0)
        with archive.connection() as db:
            raw=db.execute("SELECT summary FROM mail_threads WHERE id='legacy'").fetchone()[0]
        self.assertEqual(json.loads(raw)['updated_by'],'other')
        self.runner.process_ticket.assert_not_called()
