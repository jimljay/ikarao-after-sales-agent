"""Synthetic files/accounts/mail only. Never contacts Gmail or sends real email."""
import asyncio
import base64
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import test_api
import test_workbench
from app import main, feature_routes, review_routes
from app.mail_archive import MailArchive
from app.review_mail import read_draft,update_draft
from app.workbench_features import FeatureStore,FeatureConflict,extract_candidates,MAX_UPLOAD


class TestBusinessStore(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=FeatureStore(Path(self.tmp.name)/'features.db','support@example.com')
    def tearDown(self):self.tmp.cleanup()
    def file(self,draft='r1',name='test.pdf',actor='a',data=b'%PDF synthetic'):
        import secrets,uuid
        identifier=uuid.uuid4().hex;token=secrets.token_urlsafe(32)
        with self.s.db() as db:db.execute('INSERT INTO uploads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
           (identifier,self.s.mailbox,draft,actor,name,'application/pdf',len(data),token,time.time(),0,0,time.time()+86400))
        (self.s.folder/identifier).write_bytes(data)
        return identifier,token
    def test_settings_revision_and_mailbox_isolation(self):
        self.s.put_settings('*',{'signature':'Company'},0)
        self.s.put_settings('a',{'signature':'Personal','use_personal':True},0)
        self.assertEqual(self.s.settings('a')['signature'],'Personal')
        self.assertNotIn('signature',self.s.settings('b'))
        with self.assertRaises(FeatureConflict):self.s.put_settings('*',{},0)
        other=FeatureStore(self.s.path,'other@example.com');self.assertNotIn('signature',other.settings('a'))
        reopened=FeatureStore(self.s.path,self.s.mailbox);self.assertEqual(reopened.settings('a')['signature'],'Personal')
    def test_file_plan_direct_vs_link_and_identity_binding(self):
        identifier,token=self.file()
        self.assertEqual(self.s.upload_plan('r1',[identifier],'a','https://example.com')[0]['mode'],'attachment')
        self.assertIsNone(self.s.public_file(token))
        with self.assertRaises(FeatureConflict):self.s.upload_plan('r2',[identifier],'a','https://example.com')
        with self.assertRaises(FeatureConflict):self.s.upload_plan('r1',[identifier],'b','https://example.com')
        self.s.attach('r1',[identifier]);self.s.activate('r1')
        self.assertIsNotNone(self.s.public_file(token))
        with self.s.db() as db:db.execute('UPDATE uploads SET expires=0 WHERE id=?',(identifier,))
        self.assertIsNone(self.s.public_file(token))
    def test_executable_even_with_fake_extension_uses_download_link(self):
        for name in ['installer.exe','installer.zip','fake.pdf']:
            identifier,_=self.file(name=name,data=b'MZ executable never executed')
            self.assertEqual(self.s.upload_plan('r1',[identifier],'a','https://example.com')[0]['mode'],'link')
        identifier,_=self.file()
        self.assertEqual(self.s.upload_plan('r1',[identifier],'a','https://example.com',19*1024**2)[0]['mode'],'link')
    def test_tracking_inactive_until_final_human_send_and_expires(self):
        track=self.s.track('r1');self.s.open_event(track['token'])
        self.assertEqual(self.s.tracking_status('r1')['count'],0)
        self.s.activate('r1','sent1');self.s.open_event(track['token']);self.s.open_event(track['token'])
        self.assertEqual(self.s.tracking_status('r1')['count'],2)
        self.assertEqual(self.s.tracking_status('r1')['message_id'],'sent1')
        with self.s.db() as db:db.execute('UPDATE tracking SET expires=0')
        self.s.open_event(track['token']);self.assertEqual(self.s.tracking_status('r1')['count'],2)
    def test_customer_records_are_versioned_and_allow_multiple_orders(self):
        profile={'fields':{'name':'Synthetic'},'purchases':[{'order_number':'IKA1001'},{'order_number':'IKA1002'}]}
        self.s.put_customer('a@example.com',profile,0)
        self.assertEqual(len(self.s.customer('a@example.com')['purchases']),2)
        with self.assertRaises(FeatureConflict):self.s.put_customer('a@example.com',profile,0)
        self.assertEqual(self.s.customer('b@example.com')['revision'],0)
    def test_followup_cancelled_by_new_customer_reply_only(self):
        archive=MagicMock();archive.get.return_value={'turns':[{'is_support':False,'received_ms':1000},{'is_support':True,'received_ms':2000}]}
        self.s.put_followup('t1',{'state':'scheduled','due_at':time.time(),'customer_baseline':1000},0)
        self.assertEqual(len(self.s.followups(archive)),1)
        archive.get.return_value['turns'].append({'is_support':False,'received_ms':3000})
        self.assertEqual(self.s.followups(archive),[])
        self.assertEqual(self.s.followup('t1')['state'],'customer_replied')
    def test_parallel_rewrite_start_deduplicates_and_restart_can_retry(self):
        def start(_):return self.s.new_job('r1','rev','a')
        with ThreadPoolExecutor(max_workers=3) as pool:jobs=list(pool.map(start,range(3)))
        self.assertEqual(sum(created for _,created in jobs),1)
        self.assertEqual(len({job['id'] for job,_ in jobs}),1)
        with patch('app.workbench_features.BOOT','another-start'):
            self.assertEqual(self.s.job(jobs[0][0]['id'])['status'],'failed')
            self.assertTrue(self.s.new_job('r1','rev','a')[1])
    def test_source_candidates_ignore_support_and_quoted_history(self):
        result=extract_candidates({'thread_id':'t1','turns':[
            {'id':'s1','is_support':True,'body':'Serial number: SUPPORT123'},
            {'id':'c1','date':'today','body':'Order IKA1234\nSN: SYNTHETIC-123\nPhone: +1 555 000 1234\nShipping Address: Synthetic road 123\n\nOn Tuesday, Alex wrote:\nSerial number: QUOTED123'}]})
        self.assertTrue(any(r['field']=='serial_number' and r['value']=='SYNTHETIC-123' for r in result))
        self.assertFalse(any('SUPPORT123' in r['value'] or 'QUOTED123' in r['value'] for r in result))
        self.assertTrue(all(r['message_id']=='c1' for r in result))


class TestBusinessMime(unittest.TestCase):
    setUp=test_workbench.TestReviewMime.setUp
    def parsed_message(self):return BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(self.raw['message']['raw']))
    def test_signature_quoted_history_pixel_and_upload_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'file';path.write_bytes(b'synthetic attachment')
            footer='Best regards,\nSynthetic Team'
            options={'signature':footer,'footer':footer,'pixel':'https://example.com/review/public/opens/synthetic.gif',
                     'uploads':[{'id':'new1','mode':'attachment','mime':'text/plain','path':str(path),'filename':'notes.txt'}]}
            before=read_draft(self.g,'r1')
            body='Reply to the customer.\n\n'+footer+'\n\nOn Tuesday, Alex wrote:\n> Old text'
            view=update_draft(self.g,'r1',before['revision'],body,options)
            self.assertEqual(view['reply_body'],'Reply to the customer.')
            self.assertFalse(view['saved_signature'])
            self.assertTrue(view['tracking_enabled'])
            self.assertIn('Old text',view['quoted_body'])
            msg=self.parsed_message();self.assertEqual(len(list(msg.iter_attachments())),2)
            self.assertIn('/opens/synthetic.gif',msg.get_body(('html',)).get_content())
            self.assertEqual(msg.get_body(('plain',)).get_content().count(footer),1)
            next_options={**options,'uploads':[],'pixel':''}
            next_view=update_draft(self.g,'r1',view['revision'],body,next_options)
            self.assertFalse(next_view['tracking_enabled'])
            self.assertEqual(len(list(self.parsed_message().iter_attachments())),1)
            self.assertNotIn('/opens/synthetic.gif',self.parsed_message().get_body(('html',)).get_content())
            self.drafts.send.assert_not_called()
    def test_plain_text_draft_gets_alternative_without_dropping_body(self):
        from email.message import EmailMessage
        plain=EmailMessage();plain['To']='alex@example.com';plain.set_content('Before')
        self.raw['message']['raw']=base64.urlsafe_b64encode(plain.as_bytes()).decode()
        before=read_draft(self.g,'r1')
        update_draft(self.g,'r1',before['revision'],'After',{'pixel':'https://example.com/p.gif','uploads':[]})
        self.assertEqual(self.parsed_message().get_body(('plain',)).get_content().strip(),'After')
        self.assertIn('p.gif',self.parsed_message().get_body(('html',)).get_content())


class TestBusinessAPI(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def test_feature_endpoints_require_authentication(self):
        for path in ['/review/settings','/review/followups','/review/colleagues','/review/threads/t1/customer-profile','/review/uploads/missing']:
            self.assertEqual(self.client.get(path).status_code,401)
        self.assertEqual(self.client.get('/workbench').status_code,200)
        self.assertIn('waitRewrite',self.client.get('/workbench').text)
        self.assertNotIn('/*__FEATURES__*/',self.client.get('/workbench').text)
    def test_upload_staging_executable_link_and_public_activation(self):
        response=self.client.post('/review/drafts/r1/uploads?filename=installer.exe',headers=test_api.HEADERS,content=b'MZ synthetic executable')
        self.assertEqual(response.status_code,200,response.text)
        row=response.json();s=feature_routes.store();record=s.file(row['id'])
        self.assertEqual(self.client.get('/review/public/files/'+record['token']).status_code,404)
        self.assertEqual(self.client.get('/review/uploads/'+row['id']+'/preview',headers=test_api.HEADERS).json()['kind'],'text')
        self.assertEqual(self.client.get('/review/uploads/'+row['id']).status_code,401)
        s.attach('r1',[row['id']]);s.activate('r1')
        public=self.client.get('/review/public/files/'+record['token'])
        self.assertEqual(public.content,b'MZ synthetic executable')
        self.assertIn('attachment',public.headers['content-disposition'])
        self.gmail.send_review_draft.assert_not_called()
    def test_upload_rejects_empty_unsupported_and_oversized_chunked(self):
        self.assertEqual(self.client.post('/review/drafts/r1/uploads?filename=file.html',headers=test_api.HEADERS,content=b'<script>').status_code,422)
        self.assertEqual(self.client.post('/review/drafts/r1/uploads?filename=file.pdf',headers=test_api.HEADERS,content=b'').status_code,422)
        with patch('app.feature_routes.MAX_UPLOAD',10):
            response=self.client.post('/review/drafts/r1/uploads?filename=file.pdf',headers=test_api.HEADERS,content=(b'x'*6 for _ in range(2)))
        self.assertEqual(response.status_code,413)
        self.assertEqual(list(feature_routes.store().folder.iterdir()),[])
    def test_upload_over_json_22mb_limit_uses_bounded_stream_route(self):
        response=self.client.post('/review/drafts/r1/uploads?filename=file.mp4',headers=test_api.HEADERS,content=b'x'*(23*1024**2))
        self.assertEqual(response.status_code,200,response.text)
        s=feature_routes.store();plan=s.upload_plan('r1',[response.json()['id']],'operator','https://example.com')
        self.assertEqual(plan[0]['mode'],'link')
    def test_explicit_save_adds_footer_without_duplicate_signature(self):
        def update(did,revision,body,options):
            self.data.update(body=body,reply_body='Hi Alex, here is the answer.',managed_footer=options['footer'],editable_body=True,body_version='v2',revision='c'*64)
            return dict(self.data)
        self.gmail.update_review_draft.side_effect=update
        response=self.client.put('/review/drafts/r1',headers=test_api.HEADERS,json={
           'revision':test_workbench.REV,'body':'Hi Alex, here is the answer.\n\nBest regards,\nIkarao Team',
           'body_mode':'reply','upload_ids':[],'signature':'Best regards,\nIkarao Team','tracking':True})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.gmail.update_review_draft.call_args.args[2].count('Ikarao Team'),1)
        self.assertEqual(response.json()['reply_body'],'Hi Alex, here is the answer.\n\nBest regards,\nIkarao Team')
        self.assertEqual(feature_routes.store().tracking_status('r1')['active'],0)
        self.gmail.send_review_draft.assert_not_called()
    def test_staff_cannot_change_company_signature_but_can_change_own(self):
        from app.workbench_users import UserStore
        s=review_routes.users();s.setup(s.grant_setup(),'test.admin','Admin','1234')
        admin = s.users()[0]
        s.add(admin,'test.staff','Staff','1234','staff')
        self.client.post('/review/connect',headers={'Origin':'http://testserver'},json={'username':'test.staff','password':'1234'})
        payload={'scope':'company','revision':0,'signature':'Company'}
        self.assertEqual(self.client.put('/review/settings',headers={'Origin':'http://testserver'},json=payload).status_code,403)
        response=self.client.put('/review/settings',headers={'Origin':'http://testserver'},json={**payload,'scope':'personal','signature':'Staff','use_personal':True})
        self.assertEqual(response.status_code,200);self.assertNotIn('effective_signature',response.json())
        self.assertEqual(self.client.put('/review/settings',headers={'Origin':'https://wrong.example'},json={**payload,'scope':'personal'}).status_code,403)
    def test_settings_directory_preserves_inherited_tracking_and_separate_signature(self):
        def save(scope,section,revision,signature,tracking):
            return self.client.put('/review/settings',headers=test_api.HEADERS,json={
                'scope':scope,'section':section,'revision':revision,'signature':signature,
                'use_personal':True,'tracking_default':tracking})
        self.assertEqual(save('company','tracking',0,'unused',False).status_code,200)
        reply=save('personal','signature',0,'Fixture signature',False)
        self.assertEqual(reply.status_code,200)
        self.assertEqual(reply.json()['personal']['signature'],'Fixture signature')
        self.assertNotIn('tracking_default',self.client.get('/review/settings',headers=test_api.HEADERS).json()['personal'])
        company=save('company','tracking',1,'unused',True)
        self.assertNotIn('signature',company.json()['company'])
        self.assertTrue(self.client.get('/review/drafts/r1/composer',headers=test_api.HEADERS).json()['tracking'])
        saved=save('personal','tracking',1,'must not be stored',False)
        self.assertEqual(saved.json()['personal']['signature'],'Fixture signature')
        self.assertNotIn('effective_signature',saved.json())
        self.assertFalse(saved.json()['personal']['tracking_default'])
        self.assertEqual(save('personal','signature',1,'stale',True).status_code,409)
        self.assertEqual(self.client.get('/review/settings',headers=test_api.HEADERS).json()['personal'],saved.json()['personal'])

    def test_customer_profile_requires_confirmation_and_exact_email(self):
        self.data['turns']=[{'id':'m1','sender':'Alex <alex@example.com>','body':'SN: SYNTHETIC123','received_ms':1000}]
        response=self.client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200,response.text);self.assertEqual(response.json()['email'],'alex@example.com')
        self.assertGreater(response.json()['profile']['revision'],0)  # GET fills the durable automatic profile.
        payload={'revision':response.json()['profile']['revision'],'email':response.json()['email'],'fields':{'name':'Alex'},'purchases':[{'order_number':'IKA1234'}]}
        path='/review/threads/t1/customer-profile'
        self.assertEqual(self.client.put(path,headers=test_api.HEADERS,json=payload).status_code,422)
        self.assertEqual(self.client.put(path,headers=test_api.HEADERS,json={**payload,'confirmed':True}).status_code,200)
        self.assertEqual(self.client.put(path,headers=test_api.HEADERS,json={**payload,'confirmed':True}).status_code,409)
        self.gmail.send_review_draft.assert_not_called()
    def test_background_rewrite_reports_stages_and_preserves_draft(self):
        async def check():
            request=MagicMock();request.state.actor={'id':'operator','name':'Operator','username':'operator'}
            payload=review_routes.Rewrite(revision=test_workbench.REV,confirmed=True)
            started=await feature_routes.rewrite_job('r1',payload,request)
            await asyncio.gather(*list(feature_routes.tasks))
            return await feature_routes.job_status(started['id'])
        result=asyncio.run(check())
        self.assertEqual(result['status'],'complete',result)
        self.assertIn('body',result['result']);self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()
    def test_background_rewrite_failure_is_visible_not_an_empty_reply(self):
        self.runner.process_ticket.side_effect=TimeoutError()
        async def check():
            request=MagicMock();request.state.actor={'id':'operator','name':'Operator','username':'operator'}
            payload=review_routes.Rewrite(revision=test_workbench.REV,confirmed=True)
            started=await feature_routes.rewrite_job('r1',payload,request)
            await asyncio.gather(*list(feature_routes.tasks))
            return await feature_routes.job_status(started['id'])
        result=asyncio.run(check());self.assertEqual(result['status'],'failed');self.assertIn('超时',result['error'])
        self.gmail.update_review_draft.assert_not_called()

    def test_followup_generation_uses_context_and_only_creates_draft(self):
        self.data['turns']=[{'id':'m1','sender':'Alex <alex@example.com>','body':'My device needs help.','received_ms':1000},
                            {'id':'m2','sender':'support@ikarao.com','body':'Please try another cable.','is_support':True,'received_ms':2000}]
        self.data['latest_rfc_id']='<m2@example.com>'
        self.gmail.find_workbench_draft=MagicMock(return_value=None)
        self.gmail.create_thread_draft_and_label=MagicMock(return_value='new-followup')
        async def check():
            request=MagicMock();request.state.actor={'id':'operator','name':'Operator','username':'operator'}
            started=await feature_routes.followup_draft('t1',review_routes.AutoDraftConsent(confirmed=True),request)
            await asyncio.gather(*list(feature_routes.tasks))
            return await feature_routes.job_status(started['id'])
        result=asyncio.run(check())
        self.assertEqual(result['status'],'complete',result)
        self.assertIn('followup_instruction',self.runner.process_ticket.call_args.args[0])
        self.gmail.create_thread_draft_and_label.assert_called_once()
        self.assertEqual(self.gmail.create_thread_draft_and_label.call_args.args[1],'alex@example.com')
        self.gmail.send_review_draft.assert_not_called()

    def test_followup_customer_new_reply_blocks_generation(self):
        self.data['latest_rfc_id']='<m1@example.com>'
        async def check():
            request=MagicMock();request.state.actor={'id':'operator','name':'Operator','username':'operator'}
            started=await feature_routes.followup_draft('t1',review_routes.AutoDraftConsent(confirmed=True),request)
            await asyncio.gather(*list(feature_routes.tasks))
            return await feature_routes.job_status(started['id'])
        result=asyncio.run(check());self.assertEqual(result['status'],'failed');self.assertIn('新回复',result['error'])
        self.runner.process_ticket.assert_not_called()

    def test_gmail_rate_limit_has_specific_actionable_error(self):
        from googleapiclient.errors import HttpError
        from httplib2 import Response
        self.gmail.read_review_draft.side_effect=HttpError(Response({'status':'403'}),b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}')
        response=self.client.get('/review/drafts/r1',headers=test_api.HEADERS)
        self.assertEqual(response.status_code,429,response.text)
        self.assertIn('限流',response.json()['detail'])
        self.assertIn(int(response.headers['retry-after']),range(60,67))
