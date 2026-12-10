"""Drafts, previews and Gmail MIME with no network transport."""
import base64
import json
import unittest
from email import policy
from email.parser import BytesParser

from app import review_routes
import test_workbench as workbench
import test_workbench_dec08 as fixture


def parse(raw):
    return BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))


class CopyRecipients(unittest.TestCase):
    def setUp(self):
        self.fx=fixture.NewMail()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)

    def request(self,method,suffix='',**payload):
        return self.fx.client.request(method,fixture.DRAFT+suffix,headers=fixture.H,json=payload or None)

    def ok(self,result):
        self.assertEqual(result.status_code,200,result.text[:300])
        return result.json()

    def fields(self,d,**fields):
        return dict(revision=d['revision'],thread_revision=d['thread_revision'],signature_revision=1,
                    body_mode='reply',body='Please check the enclosed instructions.',**fields)

    def old_reply(self):
        old=workbench.TestReviewMime()
        old.setUp()
        old.message['From']=self.fx.gmail.support_email
        old.message.replace_header('To','Customer <alex@example.com>')
        self.fx.raw=dict(id='d1',message=dict(threadId='th1',id='raw1',raw=base64.urlsafe_b64encode(old.message.as_bytes()).decode()))
        self.fx.gmail.service.users().threads().get().execute.return_value=old.g.service.users().threads().get().execute.return_value
        return self.ok(self.request('GET'))

    def test_new_bcc_persists_and_only_the_approved_private_header_carries_it(self):
        blind='coordinator@example.test, stock@example.test'
        d=self.fx.create(bcc=blind)
        self.assertEqual(self.fx.create(bcc=blind)['id'],d['id'])
        self.assertEqual(d['bcc'],blind)
        f=self.ok(self.fx.client.post(fixture.DRAFT+'/uploads?filename=guide.txt',headers=fixture.H,content=b'diagram'))
        approved=self.ok(self.request('POST','/prepare-send',**self.fields(d,cc='shop@example.test',upload_ids=[f['id']],tracking=True)))
        self.assertEqual(approved['draft']['bcc'],blind)
        self.assertEqual(self.ok(self.request('GET'))['cc'],d['cc'])
        for _ in range(2):
            self.ok(self.request('POST','/send',confirmed=True,token=approved['token']))
        self.fx.transport.send.assert_called_once()
        sent=parse(self.fx.transport.send.call_args.kwargs['body']['message']['raw'])
        self.assertEqual([a.addr_spec for a in sent['Bcc'].addresses],blind.split(', '))
        self.assertEqual(str(sent['Cc']),'shop@example.test')
        self.assertEqual(next(sent.iter_attachments()).get_payload(decode=True),b'diagram')
        self.assertEqual(sent.get_body(('plain',)).get_content(),approved['draft']['body'])
        del sent['Bcc']
        for bcc in blind.split(', '):
            self.assertNotIn(bcc.encode(),sent.as_bytes())
            for part in sent.walk():
                self.assertNotIn(bcc.encode(),part.get_payload(decode=True) or b'')
        with review_routes.archive().connection() as db:
            event=db.execute("SELECT data FROM review_events WHERE action='sent'").fetchone()
        self.assertEqual(json.loads(event[0])['bcc'],blind)

    def test_reply_copy_edits_preserve_thread_and_do_not_adopt_unsaved_changes_on_cancel(self):
        d=self.old_reply()
        saved=self.ok(self.request('PUT',**self.fields(d,bcc='',cc='"Shop, East" <shop@example.test>')))
        d=self.ok(self.request('GET'))
        self.assertEqual(d['revision'],saved['revision'])
        self.assertEqual((d['bcc'],d['cc']),('','"Shop, East" <shop@example.test>'))
        original=self.fx.raw['message']['raw']
        one=self.ok(self.request('POST','/prepare-send',**self.fields(d,bcc='one@example.test')))
        two=self.ok(self.request('POST','/prepare-send',**self.fields(d,bcc='two@example.test')))
        self.assertEqual(self.fx.raw['message']['raw'],original)
        self.assertEqual(self.request('POST','/send',confirmed=True,token=one['token']).status_code,409)
        self.fx.transport.send.assert_not_called()
        self.ok(self.request('POST','/send',confirmed=True,token=two['token']))
        sent=parse(self.fx.transport.send.call_args.kwargs['body']['message']['raw'])
        self.assertEqual(str(sent['Bcc']),'two@example.test')
        for name in ('To','Cc','Subject','In-Reply-To','References'):
            self.assertEqual(str(sent.get(name,'')),str(parse(original).get(name,'')))
        self.assertEqual(next(sent.iter_attachments()).get_payload(decode=True),b'original attachment bytes')

    def test_reject_conflicting_or_invalid_addresses_before_gmail_write(self):
        d=self.old_reply()
        for changes in [dict(bcc='ALEX@example.com'),dict(bcc='COPY@example.com'),
                        dict(cc='bad address'),dict(cc='a@example.test\r\nBcc: b@example.test'),
                        dict(bcc=','.join('member'+str(i)+'@example.test' for i in range(21))),
                        dict(to='wrong@example.test'),dict(subject='Different thread')]:
            with self.subTest(changes=changes):
                self.assertIn(self.request('PUT',**self.fields(d,**changes)).status_code,(409,422))
        self.fx.transport.update.assert_not_called()
        self.fx.transport.send.assert_not_called()
