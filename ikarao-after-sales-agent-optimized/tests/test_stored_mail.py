"""Stored text on the normal authenticated browsing and incremental paths."""
import asyncio
from contextlib import ExitStack
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

from fastapi.testclient import TestClient

from app import chinese_reading, document_reading, history_tiers, mail_sync, main, review_routes, stored_mail
from app.mail_archive import MailArchive
import test_inbound_drafts
import test_workbench

ORIGIN='http://localhost'


def message(mid,text,age=0,**fields):
    return dict(id=mid,received_ms=int(time.time()*1000)-age*history_tiers.DAY,role='customer',
                sender='guest@example.test',subject='Fixture',body=text,attachments=[],**fields)


def seed(archive,thread,turns,state='pending'):
    view={'thread_id':thread,'subject':'Fixture','latest_rfc_id':f'<{thread}@example.test>','turns':turns}
    archive.save(view,{'reply_state':state,'customer':'guest@example.test',
                       'latest_customer_message_id':turns[-1]['id']},['guest@example.test'])
    return view


def login():
    users=review_routes.users()
    users.setup(users.grant_setup(),'readerTest','Reader Test','isolated-password')
    client=TestClient(main.app,base_url=ORIGIN,headers={'Origin':ORIGIN})
    response=client.post('/review/connect',json={'username':'readerTest','password':'isolated-password'})
    assert response.status_code==200,response.text
    return client


def offline(stack):
    for function in ('app.review_routes.gmail','app.review_routes.fill_mirror','app.main.gmail_call',
                     'app.inquiry_resolution.resolve','app.document_reading.profile_readings',
                     'app.customer_erp.prepare','app.llm_providers.build_llm_provider'):
        stack.enter_context(patch(function,side_effect=AssertionError('unexpected '+function)))


class StoredMail(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    def test_cached_package_model_is_visible_even_if_its_serial_needs_review(self):
        from app import customer_profiles, feature_routes, image_evidence

        client=login()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'))
            offline(stack)
            mirror=mail_sync.store()
            photo=dict(filename='label.jpg',mime_type='image/jpeg')
            turn={**message('current','Here are the requested pictures.'),'attachments':[photo]}
            seed(mirror,'package',[message('previous','Thank you.'),turn])
            stored_mail.prepare_profile(mirror,'package')
            reading=image_evidence.local(dict(kind='image',status='read',engine='tesseract',
                text='Model: Shell S2',confidence=.93,barcode_conflict=True))
            mirror.save_message_reading('package',document_reading.ENGINE,
                {**reading,**photo,'index':0,'message_id':'current'})
            path='/review/threads/package/customer-profile'
            first=client.get(path).json()
            self.assertEqual(first['inquiry']['models'],['Shell S2'])
            self.assertEqual(first['profile']['product_summary']['product'],'Shell S2')
            self.assertNotIn('serial_number',first['profile']['product_summary'])
            s=feature_routes.store()
            customer_profiles.manual_save(s,first['email'],{},[],first['profile']['revision'],'agent',
                'package',dict(models=[],revision=first['inquiry']['revision']))
            self.assertEqual(client.get(path).json()['inquiry']['models'],[])

    def test_legacy_cursor_keeps_claimed_work_across_restart(self):
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='false'):
            mirror=mail_sync.store()
            seed(mirror,'legacy',[message('old','Could you confirm delivery?',30)])
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'):
            self.assertEqual(stored_mail.claim(mirror),'legacy')
            reopened=MailArchive(mirror.path,mirror.mailbox)
            self.assertEqual(stored_mail.claim(reopened),'legacy')
            self.assertTrue(stored_mail.prepare(reopened,'legacy'))
            self.assertEqual(stored_mail.lookup(reopened,reopened.get('legacy'))['status'],'ready')

    def test_saved_mail_profile_is_enriched_before_read_only_reopen(self):
        from app import company_device_lookup, feature_routes, mailboxes

        serial = 'BKX1f14820573619'
        activate = {'status':'found','first_activated_at':'2026-02-02 07:04:37'}
        config = dict(environment='test',url='https://admin-api-test.ikarao.com/sysDevice/list',mailbox_ids=['default'])
        client = login()
        with mailboxes.init().connection() as db:
            worker_box = mailboxes.bind(mailboxes.load(db,'default'))
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',
                COMPANY_SN_LOOKUP_CONFIG=json.dumps(config),COMPANY_SN_LOOKUP_TOKEN='fixture'))
            lookup = stack.enter_context(patch.object(company_device_lookup,'activation_provider',return_value=activate))
            mirror = mail_sync.store()
            seed(mirror,'device',[message('device-mail','Break X1, Serial Number: '+serial)])
            token = mailboxes.current.set(worker_box)
            try:
                self.assertTrue(stored_mail.process(mirror,queue_chinese=False))
                asyncio.run(stored_mail.enrich_profile(mirror))
                asyncio.run(stored_mail.enrich_profile(mirror))
            finally:
                mailboxes.current.reset(token)
            lookup.assert_called_once_with(config,serial)
            profiles=feature_routes.store()
            with profiles.db() as db:
                db.execute('UPDATE company_serial_cache SET until=0')
            company_device_lookup.claim(profiles,'other-mail')
            with profiles.db() as db:
                self.assertEqual([row[0] for row in db.execute('SELECT key FROM company_serial_cache')],['other-mail'])
            for _ in range(2):
                response = client.get('/review/threads/device/customer-profile')
                self.assertEqual(response.status_code,200,response.text)
                data = response.json()
                self.assertEqual(data['profile']['product_summary']['serial_number'],serial)
                self.assertEqual(data['activation']['first_activated_at'],activate['first_activated_at'])
            lookup.assert_called_once()

    def test_saved_no_match_survives_cache_cleanup_and_only_applies_to_its_turn(self):
        from app import company_device_lookup, feature_routes, mailboxes

        serial='BKX2a25120190002'
        config=dict(environment='test',url=company_device_lookup.DEMO_URL,mailbox_ids=['default'])
        client=login()
        with mailboxes.init().connection() as db:
            worker_box=mailboxes.bind(mailboxes.load(db,'default'))

        def background(work,*args,**kwargs):
            token=mailboxes.current.set(worker_box)
            try:
                return work(*args,**kwargs)
            finally:
                mailboxes.current.reset(token)

        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',COMPANY_SN_LOOKUP_CONFIG=json.dumps(config),
                        COMPANY_SN_LOOKUP_TOKEN='fixture'), patch.object(company_device_lookup,'activation_provider',
                        return_value=company_device_lookup.result('not_found')) as provider:
            mirror=mail_sync.store()
            first=message('first','Break X2, Serial Number: '+serial)
            seed(mirror,'device',[first])
            endpoint='/review/threads/device/customer-profile'

            def activation():
                response=client.get(endpoint)
                self.assertEqual(response.status_code,200,response.text)
                return response.json()['activation']

            self.assertTrue(background(stored_mail.process,mirror,queue_chinese=False))
            self.assertEqual(activation()['reason'],'not_saved')
            provider.assert_not_called()

            background(asyncio.run,stored_mail.enrich_profile(mirror))
            provider.assert_called_once_with(config,serial)
            profiles=feature_routes.store()
            with profiles.db() as db:
                db.execute('UPDATE company_serial_cache SET until=0')
            provider.return_value=company_device_lookup.result('error','timeout')
            view=mirror.get('device',include_state=True)
            timeout=background(company_device_lookup.lookup,profiles,view,'guest@example.test',
                               require_archived=True,archived_worker=True)
            self.assertEqual(timeout['reason'],'timeout')
            saved=activation()
            self.assertEqual(saved['status'],'not_found')
            self.assertIsNone(saved['first_activated_at'])
            self.assertEqual(saved['message_id'],'first')
            self.assertEqual(provider.call_count,2)

            with patch.dict(os.environ,COMPANY_SN_LOOKUP_TOKEN='new-fixture'):
                self.assertEqual(activation()['reason'],'not_saved')
            self.assertEqual(provider.call_count,2)

            with profiles.db() as db:
                db.execute('UPDATE company_serial_cache SET until=0')
            provider.return_value=company_device_lookup.result('error','permission_denied')
            denied=background(company_device_lookup.lookup,profiles,view,'guest@example.test',
                              require_archived=True,archived_worker=True)
            self.assertEqual(denied['reason'],'permission_denied')
            self.assertEqual(activation()['reason'],'permission_denied')

            followup=message('second','Is there an update?')
            followup['received_ms']=first['received_ms']+1
            seed(mirror,'device',[first,followup])
            self.assertTrue(background(stored_mail.process,mirror,queue_chinese=False))
            self.assertEqual(activation()['reason'],'not_saved')
            self.assertEqual(provider.call_count,3)

    def test_archive_and_customer_history_do_not_fetch_or_extract_while_browsing(self):
        mirror=mail_sync.store()
        seed(mirror,'history',[message('h','I received the tracking number.',120)],'replied')
        seed(mirror,'open',[message('o','Please check the microphone.',0)])
        client=login()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',MAIL_CHINESE_READING_ENABLED='true'))
            offline(stack)
            get=lambda endpoint: client.get(endpoint)
            with patch.object(history_tiers,'_extract',side_effect=AssertionError('extract in HTTP request')):
                result=get('/review/history-text/original?thread=history&summarize=true').json()
                self.assertEqual(result['history']['status'],'missing')
                self.assertEqual(result['view']['turns'][0]['body'],'I received the tracking number.')
            self.assertTrue(stored_mail.process(mirror))
            self.assertEqual(stored_mail.lookup(mirror,mirror.get('open'))['status'],'ready')
            for _ in range(4):
                stored_mail.process(mirror)
            with patch.object(history_tiers,'_extract',side_effect=AssertionError('extract in HTTP request')):
                for _ in range(2):
                    history=get('/review/history-text/original?thread=history&summarize=true').json()
                    self.assertEqual(history['history']['status'],'ready')
                    self.assertTrue(history['history']['items'][0]['quotes'])
                    detail=get('/review/threads/history?message_id=h')
                    self.assertEqual(detail.status_code,200,detail.text)
                    self.assertEqual(detail.json()['history_view']['status'],'ready')
                    self.assertEqual(get('/review/mailbox?state=all&scope=archive').json()['total'],2)
                    self.assertEqual(get('/review/mail').json()['total'],2)
                    linked=get('/review/threads/open/customer-history').json()
                    self.assertEqual({r['thread_id'] for r in linked['threads']},{'open','history'})
                    self.assertEqual(linked['source'],'mail_archive')
                    self.assertFalse(linked['archive_complete'])
                    self.assertEqual(get('/review/threads/missing').status_code,404)
                    self.assertEqual(get('/review/threads/open/customer-profile').status_code,200)
            # A changed snapshot must never expose a previous version's summary.
            seed(mirror,'history',[message('h','Corrected tracking information.',120)],'replied')
            self.assertEqual(get('/review/history-text/original?thread=history&summarize=true').json()['history']['status'],'pending')
            self.assertTrue(stored_mail.process(mirror))
            new=get('/review/history-text/original?thread=history&summarize=true').json()['history']
            self.assertIn('Corrected',new['items'][0]['quotes'][0]['text'])

    def test_open_and_reopen_preserve_saved_drafts_and_prepared_reading(self):
        client=login()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',MAIL_CHINESE_READING_ENABLED='true'))
            offline(stack)
            mirror=mail_sync.store()
            turn=message('m1','When is delivery?',0)
            seed(mirror,'t1',[turn])
            mirror.save_message_reading('t1',document_reading.ENGINE,{
                'message_id':'m1','index':0,'filename':'attachment.txt','status':'read','text':'stored receipt text'})
            reply=review_routes.archive()
            reply.event('t1','draft-existing','edited',{'parent_message_id':'m1','reply_body':'My existing reply about delivery.'})
            path='/review/threads/t1/prepare-reply'
            for _ in range(2):
                opened=client.post(path,json={'confirmed':True,'message_id':'m1'})
                self.assertEqual(opened.status_code,200,opened.text)
                self.assertTrue(opened.json()['stored_only'])
                self.assertEqual(opened.json()['provisional']['body'],'My existing reply about delivery.')
                self.assertTrue(opened.json()['verification_required'])
            self.assertEqual(client.get('/review/drafts').json()['drafts'][0]['id'],'draft-existing')
            local=client.get('/review/drafts/draft-existing').json()
            self.assertEqual(local['reply_body'],'My existing reply about delivery.')
            self.assertIsNone(local['revision'])
            self.assertEqual(client.get('/review/threads/t1/verified-draft?opening=true&message_id=m1').json()['status'],'unverified')
            detail=client.get('/review/threads/t1?message_id=m1').json()
            self.assertEqual(detail['attachment_readings'][0]['text'],'stored receipt text')
            seed(mirror,'unprepared',[message('u','What should I do?')])
            wait=client.post('/review/threads/unprepared/prepare-reply',json={'confirmed':True,'message_id':'u'}).json()
            self.assertIsNone(wait['job_id'])
            self.assertEqual(wait['reason'],'waiting_for_saved_draft')

    def test_explicit_verification_reuses_the_live_draft_for_composer_data(self):
        client=login()
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'):
            turn=message('m1','When is delivery?')
            view=seed(mail_sync.store(),'t1',[turn])
            body='This is my existing reply.'
            review_routes.archive().event('t1','saved-draft','edited',{'parent_message_id':'m1','reply_body':body})
            live={**view,'id':'saved-draft','revision':'live-revision','thread_revision':'live-thread',
                  'parent_rfc_id':view['latest_rfc_id'],'stale':False,'body':body,
                  'composer_saved':True,'tracking_enabled':False,'managed_upload_ids':[]}
            with patch.object(review_routes,'gmail',AsyncMock(return_value=live)) as gmail:
                endpoint='/review/threads/t1/verified-draft?message_id=m1'
                opening=client.get(endpoint+'&opening=true')
                self.assertEqual(opening.json(),{'status':'unverified'})
                gmail.assert_not_awaited()
                verified=client.get(endpoint)
                self.assertEqual(verified.status_code,200,verified.text)
                result=verified.json()
                self.assertEqual(result['draft']['revision'],'live-revision')
                self.assertFalse(result['composer']['tracking'])
                self.assertEqual(result['composer']['uploads'],[])
                gmail.assert_awaited_once_with('read_review_draft','saved-draft')

    def test_direct_review_uses_one_live_bundle_and_keeps_a_conflicting_draft(self):
        client=login()
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',HUMAN_SEND_ENABLED='true'):
            turn=message('m1','When is delivery?')
            view=seed(mail_sync.store(),'t1',[turn])
            baseline='This is the saved delivery reply.'
            review_routes.archive().event('t1','saved-draft','edited',{'parent_message_id':'m1','reply_body':baseline})
            opened=client.post('/review/threads/t1/prepare-reply',json={'confirmed':True,'message_id':'m1'})
            self.assertEqual(opened.status_code,200,opened.text)
            ref=opened.json()['stored_review']
            live={**view,'id':'saved-draft','revision':'a'*64,'thread_revision':'b'*64,
                  'parent_rfc_id':view['latest_rfc_id'],'stale':False,'body':baseline,'reply_body':baseline,
                  'to':'guest@example.test','subject':'Re: Fixture','cc':'','bcc':'','attachments':[],
                  'composer_saved':True,'tracking_enabled':False,'managed_upload_ids':[]}
            outgoing='This edit answers the delivery question.'
            bundle={'view':live,'raw_draft':{'id':'saved-draft'}}

            async def provider(method,*args,**kwargs):
                if method=='read_review_draft_bundle':
                    return bundle
                if method=='prepare_review_snapshot':
                    self.assertIs(kwargs['preloaded'],bundle)
                    self.assertIs(kwargs['verify'],False)
                    return {'view':{**live,'body':outgoing},'raw':'fixture-only'}
                raise AssertionError(method)

            payload={'stored_review':ref,'body':outgoing}
            path='/review/drafts/saved-draft/prepare-send'
            with patch.object(review_routes,'gmail',AsyncMock(side_effect=provider)) as gmail:
                result=client.post(path,json=payload)
                self.assertEqual(result.status_code,200,result.text)
                self.assertTrue(result.json()['token'])
                self.assertEqual(result.json()['draft']['body'],outgoing)
                self.assertEqual([call.args[0] for call in gmail.await_args_list],
                                 ['read_review_draft_bundle','prepare_review_snapshot'])
                gmail.reset_mock()
                live.update(body='Changed elsewhere.',reply_body='Changed elsewhere.')
                conflict=client.post(path,json=payload)
                self.assertEqual(conflict.status_code,200,conflict.text)
                self.assertEqual(conflict.json()['status'],'draft_changed')
                self.assertNotIn('token',conflict.json())
                self.assertEqual(conflict.json()['draft']['body'],'Changed elsewhere.')
                gmail.assert_awaited_once_with('read_review_draft_bundle','saved-draft')
                gmail.reset_mock()
                blocked=client.post(path,json={**payload,'stored_review':{**ref,'message_id':'wrong'}})
                self.assertEqual(blocked.status_code,409,blocked.text)
                gmail.assert_not_awaited()

    def test_backlog_only_queues_pending_threads_and_keeps_budget_on_restart(self):
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',MAIL_CHINESE_READING_ENABLED='true'):
            mirror=mail_sync.store()
            for state in ('replied','notice','no_reply'):
                seed(mirror,state,[message(state,'Please check delivery.',50)],state)
                if state=='no_reply':
                    with mirror.connection() as db:
                        db.execute("""UPDATE mail_threads SET summary=json_set(summary,'$.disposition',json('{}'))
                                    WHERE id='no_reply'""")
                self.assertTrue(stored_mail.prepare(mirror,state))
                self.assertIsNone(chinese_reading.claim(mirror))
            for thread in ('old1','old2'):
                seed(mirror,thread,[message('one','Please check delivery.',50),message('two','Any news?',49)])
                self.assertTrue(stored_mail.prepare(mirror,thread))
            first=chinese_reading.claim(mirror)
            self.assertEqual((first['mode'],first['message_id'],first['priority']),('thread_summary','__thread__',-1))
            reopened=MailArchive(mirror.path,mirror.mailbox)
            self.assertIsNone(chinese_reading.claim(reopened))
            seed(mirror,'new',[message('new','Please reply about the microphone.')])
            mirror.update_state(inbound_arrivals=[('new','new')])
            self.assertEqual(chinese_reading.claim(reopened)['thread_id'],'new')
            with patch('app.chinese_reading.time.time',return_value=time.time()+16):
                second=chinese_reading.claim(reopened)
            self.assertEqual(second['priority'],-1)
            self.assertNotEqual(second['thread_id'],first['thread_id'])
            with mirror.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM mail_chinese_reading").fetchone()[0],3)
                self.assertEqual(db.execute("SELECT count(*) FROM mail_chinese_reading WHERE mode='summary'").fetchone()[0],0)

    def test_legacy_summary_stays_manual_only_and_explicit_translation_works(self):
        client=login()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',MAIL_CHINESE_READING_ENABLED='true'))
            offline(stack)
            mirror=mail_sync.store()
            view=seed(mirror,'t1',[message('m1','When will it arrive?')])
            uri='/review/threads/t1/messages/m1/chinese-reading'
            self.assertEqual(client.post(uri).json()['status'],'missing')
            self.assertIsNone(chinese_reading.claim(mirror))
            self.assertTrue(stored_mail.process(mirror))
            self.assertEqual(client.get(uri).json()['status'],'missing')
            thread_uri='/review/threads/t1/thread-summary'
            self.assertEqual(client.get(thread_uri).json()['status'],'pending')
            model=AsyncMock(side_effect=[
                SimpleNamespace(raw_text=json.dumps(dict(status_summary='询问何时到货',
                    timeline=[dict(date='',role='customer',summary='询问何时到货')],collected=[],
                    commitments=[],missing_items=[],open_questions=[],deadline='',deadline_quote=''))),
                SimpleNamespace(raw_text=json.dumps({'translation':'什么时候到货？'}))])
            provider=SimpleNamespace(generate_with_tools=model)
            self.assertTrue(asyncio.run(chinese_reading.process(mirror,main.get_settings(),provider)))
            self.assertEqual(client.get(thread_uri).json()['summary']['status_summary'],'询问何时到货')
            self.assertEqual(client.get(uri+'?mode=translation').json()['status'],'missing')
            self.assertEqual(client.post(uri+'?mode=translation').json()['status'],'pending')
            self.assertTrue(asyncio.run(chinese_reading.process(mirror,main.get_settings(),provider)))
            reopened=MailArchive(mirror.path,mirror.mailbox)
            entry=chinese_reading.source(view,mirror.mailbox,'t1','m1')
            self.assertEqual(chinese_reading.lookup(reopened,entry,'translation')['translation'],'什么时候到货？')
            self.assertEqual(client.get(uri+'?mode=translation').json()['translation'],'什么时候到货？')
            self.assertFalse(asyncio.run(chinese_reading.process(reopened,main.get_settings(),provider)))
            self.assertEqual(model.await_count,2)
            second=MailArchive(mirror.path,'other@example.test')
            other=seed(second,'t1',[message('m1','When will it arrive?')])
            self.assertEqual(stored_mail.lookup(second,other)['status'],'pending')
            self.assertEqual(chinese_reading.lookup(second,entry,'translation')['status'],'missing')


class IncrementalStoredMail(unittest.TestCase):
    setUp=test_inbound_drafts.InboundDrafts.setUp
    tearDown=test_inbound_drafts.InboundDrafts.tearDown
    ready=test_inbound_drafts.InboundDrafts.ready
    ingest=test_inbound_drafts.InboundDrafts.ingest

    def test_new_gmail_history_mirrors_then_prepares_background_text(self):
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',MAIL_CHINESE_READING_ENABLED='true'):
            self.ingest()
            view=self.archive.get('t1')
            self.assertEqual(stored_mail.lookup(self.archive,view)['status'],'pending')
            with patch('app.main.gmail_call',side_effect=AssertionError('unexpected second Gmail read')):
                self.assertTrue(stored_mail.process(self.archive))
                stored_mail.process(self.archive)
            self.assertEqual(stored_mail.lookup(self.archive,view)['status'],'ready')
            with self.archive.connection() as db:
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT message_id,mode,priority FROM mail_chinese_reading")],[('__thread__','thread_summary',0)])
