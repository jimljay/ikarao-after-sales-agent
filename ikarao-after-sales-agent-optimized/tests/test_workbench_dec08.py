"""Offline API through the real MIME adapter with a strictly in-memory Gmail transport."""
import base64
import json
import unittest
import uuid
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import test_api
import test_workbench
from test_sn_device import SerialClues as _Clues, view
from app import main
from app.gmail_client import GmailServiceClient
from app.mail_archive import CUTOFF_MS
from app.mail_sync import store
from app.workbench_compose import envelope

H=test_api.HEADERS
SIG='  售后  Support & Help\n\n  Team É  '
MAIL='/review/compose/drafts'
DRAFT='/review/drafts/d1'

class NewMail(unittest.TestCase):
    ready=test_api.TestAPI.ready
    tearDown=test_workbench.TestWorkbench.tearDown
    def setUp(self):
        test_workbench.TestWorkbench.setUp(self)
        g=object.__new__(GmailServiceClient)
        g.support_email=self.settings.support_email
        g.service=MagicMock()
        users=g.service.users()
        users.getProfile().execute.return_value={'emailAddress':g.support_email}
        users.threads().get().execute.return_value={'messages':[]}
        self.gmail=g
        main._gmail_client=g
        self.transport=d=users.drafts()
        self.raw={}
        def write(**kw):
            self.raw={'id':'d1','message':{'threadId':'th1','id':'raw-msg',**kw['body']['message']}}
            return MagicMock(execute=lambda:self.raw)
        d.create.side_effect=write
        d.update.side_effect=write
        d.get.return_value.execute.side_effect=lambda:self.raw
        d.send.return_value.execute.return_value={'id':'sent-test','threadId':'th1'}
        self.payload=dict(to='qa@example.test',cc='a@example.test,b@example.test',subject='Subject 测试',
                          body='Body with spaces.  ',signature_revision=1,request_id=str(uuid.uuid4()),confirmed=True)
        self.signature(SIG,0)
    def signature(self,value,rev):
        r=self.client.put('/review/settings',json=dict(section='signature',scope='personal',signature=value,revision=rev),headers=H)
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['personal']['signature'],value)
    def create(self,**kw):
        r=self.client.post(MAIL,headers=H,json={**self.payload,**kw})
        self.assertEqual(r.status_code,200,r.text)
        return r.json()['draft']
    def fields(self,d,**kw):
        return dict(dict(body='Updated text.',to='fresh@example.test',subject='New 标题',cc='',
                         revision=d['revision'],thread_revision=d['thread_revision'],signature_revision=1,upload_ids=[],body_mode='reply'),**kw)
    def test_new_draft_repeat_save_reopen_attach_preview_and_final_mime(self):
        d=self.create()
        self.assertEqual(d['editor_body'],self.payload['body'])
        self.assertEqual(d['reply_body'],self.payload['body']+'\n\n'+SIG)
        self.assertEqual(self.create()['id'],'d1')
        self.transport.create.assert_called_once()
        r=self.client.post(DRAFT+'/uploads?filename=proof.txt',headers=H,content=b'sample data')
        self.assertEqual(r.status_code,200,r.text)
        ids=[r.json()['id']]
        r=self.client.put(DRAFT,headers=H,json=self.fields(d,upload_ids=ids))
        self.assertEqual(r.status_code,200,r.text)
        d=self.client.get(DRAFT,headers=H).json()
        self.assertEqual((d['editor_body'],d['cc'],d['to']),('Updated text.','','fresh@example.test'))
        r=self.client.post(DRAFT+'/prepare-send',headers=H,json=self.fields(d,body='Current edit.',cc='final@example.test',upload_ids=ids))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['draft']['reply_body'],'Current edit.\n\n'+SIG)
        self.transport.send.assert_not_called()
        for _ in range(2):
            sent=self.client.post(DRAFT+'/send',headers=H,json={'confirmed':True,'token':r.json()['token']})
            self.assertEqual(sent.status_code,200,sent.text)
        self.transport.send.assert_called_once()
        msg=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(self.transport.send.call_args.kwargs['body']['message']['raw']))
        self.assertEqual(msg.get_body(('plain',)).get_content(),r.json()['draft']['reply_body'])
        self.assertEqual((str(msg['Cc']),str(msg['Subject'])),('final@example.test','New 标题'))
        self.assertEqual(next(msg.iter_attachments()).get_payload(decode=True),b'sample data')
        self.assertIsNone(msg['In-Reply-To'])
    def test_superseded_preview_never_competes_for_the_write_lease(self):
        d=self.create()
        def preview(to):
            result=self.client.post(DRAFT+'/prepare-send',headers=H,json=self.fields(d,to=to))
            self.assertEqual(result.status_code,200,result.text)
            return dict(confirmed=True,token=result.json()['token'])
        first=preview('first@example.test')
        second=preview('second@example.test')
        with patch('app.review_routes.writer',side_effect=AssertionError('obsolete tab acquired writer')):
            self.assertEqual(self.client.post(DRAFT+'/send',headers=H,json=first).status_code,409)
        self.transport.send.assert_not_called()
        self.assertEqual(self.client.post(DRAFT+'/send',headers=H,json=second).status_code,200)
        self.transport.send.assert_called_once()

    def test_explicit_empty_and_stale_signature(self):
        d=self.create()
        self.signature('',1)
        self.assertEqual(self.client.put(DRAFT,json=self.fields(d),headers=H).status_code,409)
        r=self.client.post(DRAFT+'/prepare-send',headers=H,json=self.fields(d,signature_revision=2))
        self.assertEqual(r.json()['draft']['reply_body'],'Updated text.')
        self.signature('Other',2)
        self.assertEqual(self.client.post(DRAFT+'/send',headers=H,json=dict(token=r.json()['token'],confirmed=True)).status_code,409)
        self.transport.send.assert_not_called()
    def test_injection_invalid_channel_and_unknown_create(self):
        for change in [dict(cc='a@example.test\nBcc:x@example.test'),dict(channel='amazon'),dict(to='a@example.test,b@example.test'),dict(subject='x\r\nBcc: y'),dict(cc='qa@example.test')]:
            r=self.client.post(MAIL,json={**self.payload,**change},headers=H)
            self.assertIn(r.status_code,[403,409,422])
        self.transport.create.assert_not_called()
        self.transport.create.side_effect=TimeoutError()
        for _ in range(2):
            r=self.client.post(MAIL,json=self.payload,headers=H)
            self.assertGreaterEqual(r.status_code,400)
        self.transport.create.assert_called_once()
    def test_ai_assistance_never_creates_or_sends(self):
        body='Please let us know how we can help with your order.'
        self.runner.provider.generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text=json.dumps(dict(draft_reply=body))))
        r=self.client.post('/review/compose/assist',headers=H,json=dict(subject='Question',body='Ask how we can help.',confirmed=True))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['body'],body)
        self.assertFalse(self.runner.provider.generate_with_tools.call_args.kwargs['tools'])
        self.transport.send.assert_not_called()
        self.transport.create.assert_not_called()
    def test_date_order_is_inbound_not_draft_or_reply(self):
        archive=store()
        for i in range(212):
            tid='d'+str(i)
            turns=[dict(id=tid,received_ms=CUTOFF_MS+i//2+1),dict(id='reply',is_support=True,received_ms=CUTOFF_MS+800-i)]
            archive.save(dict(thread_id=tid,turns=turns),dict(reply_state='replied',latest_customer_message_id=tid),[])
        for sort in ('newest','oldest','waiting'):
            token='';threads=[]
            while True:
                r=self.client.get('/review/mailbox',headers=H,params=dict(state='replied',sort=sort,page_token=token)).json()
                threads.extend(r['threads'])
                token=r['next_page_token']
                if not token:break
            self.assertEqual(len({x['id'] for x in threads}),212)
            dates=[x['customer_received_ms'] for x in threads]
            self.assertEqual(dates,sorted(dates,reverse=sort=='newest'))

class SerialPriority(unittest.TestCase):
    setUp=_Clues.setUp
    resolve=_Clues.resolve
    summary=_Clues.summary
    def test_subject_or_image_and_conflicting_complete_numbers(self):
        subject='Help with BKX1b00023456789'
        for value,confidence,conflict in [('BKX1b00023456789',.99,False),('BKX1b00099999999',.99,True),('BKX1b00099999999',.2,False)]:
            v=view('Help please.',subject=subject,attachment_readings=[dict(message_id='m1',text=value,engine='ocr',confidence=confidence,status='read')])
            inquiry=self.resolve(v)
            self.assertEqual(inquiry['sn_conflict'],conflict)
            self.assertEqual(self.summary(v,inquiry).get('serial_number'),None if conflict else 'BKX1b00023456789')
    def test_title_is_not_used_for_order_url_or_correction(self):
        for subject in ('Order number: BKX1b00023456789','https://example.test/BKX1b00023456789','BKX01'):
            v=view('Help',subject=subject)
            self.assertNotIn('serial_number',self.summary(v,self.resolve(v)))
        v=view('Correction: the correct serial is GDS02a9876543',subject='Re: BKX1b00023456789')
        self.assertEqual(self.summary(v,self.resolve(v))['serial_number'],'GDS02a9876543')
del _Clues

class SignatureIsolation(unittest.TestCase):
    import test_workbench_accounts as _accounts
    ready=test_api.TestAPI.ready
    setUp=_accounts.TestWorkbenchAccounts.setUp
    tearDown=_accounts.TestWorkbenchAccounts.tearDown
    login=_accounts.TestWorkbenchAccounts.login

    def test_personal_signature_scope_and_explicit_clear(self):
        from fastapi.testclient import TestClient
        from app.mail_display import DEFAULT_SIGNOFF
        self.login(self.client)
        admin=TestClient(main.app)
        self.login(admin,'test.admin')
        def read(c):
            return c.get('/review/settings').json()['personal']
        for i,value in enumerate([SIG,'']):
            r=self.client.put('/review/settings',headers=self._accounts.ORIGIN,
                              json=dict(revision=i,scope='personal',section='signature',signature=value))
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(read(self.client)['signature'],value)
            self.assertTrue(read(self.client)['signature_configured'])
            self.assertEqual(read(admin)['signature'],DEFAULT_SIGNOFF)
            self.assertFalse(read(admin)['signature_configured'])
        self.assertEqual(self.client.put('/review/settings',headers=self._accounts.ORIGIN,
                         json=dict(revision=0,scope='company',section='signature',signature=SIG)).status_code,403)

    def test_supplement_placeholder_and_saved_manual_text(self):
        from app.mail_display import DEFAULT_SIGNOFF
        from app.workbench_compose import editor_body
        value=dict(manual_supplement=True,reply_body='\n\n'+DEFAULT_SIGNOFF)
        self.assertEqual(editor_body(value),'')
        value.update(composer_saved=True,reply_body='I edited this.\n\n'+DEFAULT_SIGNOFF)
        self.assertEqual(editor_body(value),value['reply_body'])
