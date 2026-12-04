"""Private attachment preview/download tests, synthetic bytes only."""
import base64
import unittest
from unittest.mock import MagicMock
import test_api
import test_workbench
from app.review_attachments import read_attachment, AttachmentError, MAX_BYTES

class TestAttachmentReads(unittest.TestCase):
    def setUp(self):
        self.client=MagicMock()
        self.api=self.client.service.users.return_value.messages.return_value
        self.msg={'threadId':'t1','payload':{'parts':[{'filename':'photo.jpg','mimeType':'image/jpeg',
            'body':{'attachmentId':'a1','size':5}}]}}
        self.api.get.return_value.execute.return_value=self.msg
        self.api.attachments.return_value.get.return_value.execute.return_value={'data':base64.urlsafe_b64encode(b'photo').decode()}
    def test_binary_fetched_only_for_explicit_attachment_read(self):
        result=read_attachment(self.client,'t1','m1',0)
        self.assertEqual(result['data'],b'photo');self.assertEqual(result['filename'],'photo.jpg')
        self.api.attachments.return_value.get.assert_called_once_with(userId='me',messageId='m1',id='a1')
    def test_wrong_thread_or_index_never_downloads_a_binary(self):
        for tid,index in [('wrong',0),('t1',10),('t1',-1)]:
            with self.assertRaises(AttachmentError):read_attachment(self.client,tid,'m1',index)
        self.api.attachments.return_value.get.assert_not_called()
    def test_oversize_declared_attachment_rejected_before_download(self):
        self.msg['payload']['parts'][0]['body']['size']=MAX_BYTES+1
        with self.assertRaises(AttachmentError) as failure:read_attachment(self.client,'t1','m1',0)
        self.assertEqual(failure.exception.status_code,413)
        self.api.attachments.return_value.get.assert_not_called()
    def test_inline_data_and_invalid_data(self):
        self.msg['payload']['parts'][0]['body']={'data':'aGk='}
        self.assertEqual(read_attachment(self.client,'t1','m1',0)['data'],b'hi')
        self.msg['payload']['parts'][0]['body']={'data':'!broken!'}
        with self.assertRaises(AttachmentError):read_attachment(self.client,'t1','m1',0)

class TestAttachmentRoute(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def test_auth_headers_active_content_and_no_history_import(self):
        path='/review/threads/t1/messages/m1/attachments/0'
        self.gmail.read_workbench_attachment=MagicMock(return_value={'data':b'fake image','filename':'photo.jpg','mime_type':'image/jpeg'})
        self.assertEqual(self.client.get(path).status_code,401)
        response=self.client.get(path,headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200);self.assertEqual(response.headers['content-type'],'image/jpeg')
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertIn('inline',response.headers['content-disposition'])
        self.gmail.read_workbench_attachment.return_value={'data':b'<script>bad()</script>','filename':'../test\r\n.html','mime_type':'text/html'}
        response=self.client.get(path,headers=test_api.HEADERS)
        self.assertEqual(response.headers['content-type'],'application/octet-stream')
        self.assertTrue(response.headers['content-disposition'].startswith('attachment;'))
        self.assertNotIn('\r',response.headers['content-disposition'])
        self.assertEqual(self.client.get('/review/history',headers=test_api.HEADERS).json()['total'],0)
        self.gmail.send_review_draft.assert_not_called();self.runner.process_ticket.assert_not_called()
