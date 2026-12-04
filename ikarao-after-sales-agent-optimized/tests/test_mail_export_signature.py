"""Server-side selection/count parity, literal Excel values, auditable MIME signatures."""
import base64
import io
from email import policy
from email.parser import BytesParser
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from openpyxl import load_workbook

import test_api
import test_workbench
from app import mail_disposition,mail_export_jobs,review_routes
from app.mail_archive import CUTOFF_MS,MailArchive
from app.mail_export import write_export
from app.mail_sync import store
from app.review_archive import ReviewArchive
from app.review_mail import read_draft,prepare_snapshot,send_snapshot,validate_view,ReviewConflict


def save_thread(archive,tid,ms,*,raw=True):
    turns=[];messages=[]
    for mid,sender,to,labels,body,parent in [
        ('in','buyer@example.test','support@ikarao.com',['INBOX'],'=1+1'+'🙂'*34000,None),
        ('out','support@ikarao.com','buyer@example.test',['SENT'],'Real reply','in'),
        ('next','support@ikarao.com','buyer@example.test',['SENT'],'Follow-up','out'),
        ('wrong','support@ikarao.com','other@example.test',['SENT'],'Unrelated to buyer','in'),
        ('draft','support@ikarao.com','buyer@example.test',['DRAFT'],'Unsent','in')]:
        mid=tid+mid
        headers={'From':sender,'To':to,'Subject':'=one search','Message-ID':'<'+mid+'>'}
        if parent:headers['In-Reply-To']='<'+tid+parent+'>'
        messages.append({'id':mid,'labelIds':labels,'internalDate':str(ms),'payload':{'headers':[{'name':k,'value':v} for k,v in headers.items()]}})
        if 'DRAFT' not in labels:turns.append({'id':mid,'sender':sender,'subject':'=one search','body':body,'is_support':'SENT' in labels,'received_ms':ms})
    archive.save({'thread_id':tid,'subject':'=one search','turns':turns},{'subject':'=one search','reply_state':'replied'},[],
                 {'id':tid,'messages':messages} if raw else None)


class ExportStore(unittest.TestCase):
    def test_snapshot_across_cutoff_and_boundaries_preserves_text_and_confirmed_sends(self):
        with tempfile.TemporaryDirectory() as temp:
            a=MailArchive(Path(temp)/'archive.db','support@ikarao.com')
            save_thread(a,'old',CUTOFF_MS-5000);save_thread(a,'current',CUTOFF_MS+1)
            save_thread(MailArchive(a.path,'other@example.test'),'foreign',CUTOFF_MS+1)
            path=Path(temp)/'book.xlsx'
            for mode,scope,count in [('messages','archive',8),('conversations','archive',6),('messages','recent',4)]:
                expected=write_export(a,path,'all','=one',scope,mode)
                self.assertEqual(expected[1],count)
                self.assertEqual(mail_export_jobs.count_snapshot(a,'all','=one',scope,mode),expected)
                book=load_workbook(path,read_only=True)
                rows=list(book['邮件1'].rows)[1:]
                self.assertTrue(all(c.data_type!='f' for row in rows for c in row))
                self.assertEqual(''.join(r[7].value for r in rows if r[9].value=='currentin'),'=1+1'+'🙂'*34000)
                self.assertFalse(any(r[9].value.startswith('foreign') for r in rows))
                self.assertNotIn('currentdraft',[r[9].value for r in rows])
                if mode=='conversations':self.assertNotIn('currentwrong',[r[9].value for r in rows])
                book.close()

    def test_disposition_without_snapshot_is_explicit_and_counted_once(self):
        with tempfile.TemporaryDirectory() as temp:
            a=MailArchive(Path(temp)/'archive.db','one@example.test')
            mail_disposition.set_status(a,{'thread_id':'cold','turns':[{'id':'m','sender':'buyer@example.test'}]},
                                        'm',True,{'id':'staff','name':'Staff'},0)
            for mode,num in [('messages',1),('conversations',0)]:
                counts=write_export(a,Path(temp)/'book.xlsx','no_reply','','archive',mode)
                self.assertEqual(counts[1],num)
                self.assertEqual(mail_export_jobs.count_snapshot(a,'no_reply','','archive',mode),counts)


class ExportAPI(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown

    def test_job_owner_access_scope_and_preflight_parity(self):
        a=store();save_thread(a,'t',CUTOFF_MS-1)
        route='/review/mailbox/export-jobs'
        self.assertEqual(self.client.post(route,json={}).status_code,401)
        self.assertEqual(self.client.post(route,json={'mailbox':'another'},headers=test_api.HEADERS).status_code,422)
        before=self.client.get('/review/mailbox?state=all',headers=test_api.HEADERS)
        self.assertEqual(before.json()['total'],0)
        self.assertEqual(self.client.get('/review/mailbox?state=all&scope=archive',headers=test_api.HEADERS).json()['total'],1)
        key=self.client.post(route,json={'mode':'conversations'},headers=test_api.HEADERS).json()['id']
        for attempt in range(100):
            job=self.client.get(route+'/'+key,headers=test_api.HEADERS).json()
            if job['status']!='preparing':break
            time.sleep(.02)
        self.assertEqual(job['status'],'ready',job)
        with self.assertRaises(Exception) as ctx:mail_export_jobs.status(key,'different',a.mailbox,download=True)
        self.assertEqual(ctx.exception.status_code,404)
        with self.assertRaises(Exception) as ctx:mail_export_jobs.status(key,'operator','other@example.test',download=True)
        self.assertEqual(ctx.exception.status_code,404)
        file=self.client.get(job['download_url'],headers=test_api.HEADERS)
        self.assertEqual(int(file.headers['X-Export-Messages']),3)
        book=load_workbook(io.BytesIO(file.content),read_only=True);self.assertIn('邮件1',book.sheetnames);book.close()
        mail_export_jobs.expire(key)
        self.gmail.send_review_draft.assert_not_called()


class SignatureMime(unittest.TestCase):
    setUp=test_workbench.TestReviewMime.setUp
    def test_legacy_machine_signature_one_selected_footer_in_final_mime(self):
        old='我们已经收到照片。\n\n祝好，\nIkarao 客户支持团队'
        footer='Ikarao Team'
        del self.message['Cc'];del self.message['Bcc']
        self.message.get_body(('plain',)).set_content(old)
        self.raw['message']['raw']=base64.urlsafe_b64encode(self.message.as_bytes()).decode()
        view=read_draft(self.g,'r1')
        payload=SimpleNamespace(upload_ids=[],body=old,body_mode='reply',signature='Best regards,\ncpy')
        opts={'footer':'','uploads':[],'pixel':''}
        with tempfile.TemporaryDirectory() as temp:
            archive=ReviewArchive(str(Path(temp)/'audit.db'))
            archive.event(view['thread_id'],view['id'],'generated',{'draft_reply':old})
            with patch.object(review_routes,'archive',return_value=archive),patch('app.feature_routes.compose_options',return_value=(None,opts)):
                payload.body=review_routes.editable_draft_body(view)
                composed,_,_=review_routes.compose_edit(view,payload,None)
                self.assertEqual(composed,'我们已经收到照片。\n\n祝好，\n'+footer)
                snap=prepare_snapshot(self.g,'r1',view['revision'],view['thread_revision'],composed,opts)
                self.drafts.send.return_value.execute.return_value={'id':'fake-sent'}
                send_snapshot(self.g,'r1',view['revision'],view['thread_revision'],snap['raw'])
                sent=self.drafts.send.call_args.kwargs['body']['message']['raw']
                self.assertEqual(sent,snap['raw'])
                mime=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(sent))
                for typ in ['plain','html']:
                    authored=mime.get_body((typ,)).get_content()
                    self.assertNotIn('客户支持团队',authored);self.assertNotIn('cpy',authored);self.assertEqual(authored.count(footer),1)
                archive.event(view['thread_id'],view['id'],'edited',{'reply_body':old})
                payload.body=old
                self.assertIn('Ikarao 客户支持团队',review_routes.compose_edit(view,payload,None)[0])
                payload.body='The reference code ends in cpy'
                self.assertEqual(review_routes.compose_edit(view,payload,None)[0],payload.body)
                with self.assertRaises(ReviewConflict):validate_view({**view,'cc':'bad address'})

    def test_exact_single_line_footer_does_not_remove_part_of_an_authored_sentence(self):
        from app.mail_display import without_footer,split_generated_signature
        self.assertEqual(split_generated_signature('The device is ready.\n\nBest regards, Ikarao Support')[0],'The device is ready.')
        self.assertEqual(without_footer('Please contact cpy','cpy'),'Please contact cpy')
        self.assertEqual(without_footer('Please contact us.\n\ncpy','cpy'),'Please contact us.')
