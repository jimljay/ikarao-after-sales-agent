"""Actual document parsing, fake OCR/Gmail/model; no real sends."""
import asyncio
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch,MagicMock
import pymupdf
from openpyxl import Workbook
import test_api
import test_workbench
from app import main
from app.document_reading import read_document,DocumentError,inspect_files

class TestDocuments(unittest.TestCase):
    def test_text_pdf_reads_every_page_and_preview_renders_pixels(self):
        doc=pymupdf.open()
        for text in ['First page asks for help','Second page gives device number S2-1234']:
            page=doc.new_page();page.insert_text((50,80),text)
        data=doc.tobytes();doc.close()
        value=read_document(data,'case.pdf','application/pdf')
        self.assertEqual(value['pages_read'],2);self.assertIn('S2-1234',value['text'])
        from app.document_reading import preview
        self.assertTrue(preview(data,'case.pdf','application/pdf',1).startswith(b'\x89PNG'))
    def test_pdf_with_scanned_page_waits_for_ocr(self):
        doc=pymupdf.open();doc.new_page();data=doc.tobytes();doc.close()
        with patch('app.document_reading.ocr_image',return_value={'text':'Scanned order IKA9999','engine':'fake'}):
            value=read_document(data,'scan.pdf','application/pdf')
        self.assertIn('IKA9999',value['text']);self.assertEqual(value['pages_read'],1)
    def test_workbook_reads_every_sheet_without_running_formulas(self):
        book=Workbook();book.active['A1']='First sheet';book.create_sheet('Other')['A1']='=1+2'
        out=io.BytesIO();book.save(out)
        value=read_document(out.getvalue(),'case.xlsx','application/octet-stream')
        self.assertIn('First sheet',value['text']);self.assertIn('=1+2',value['text']);self.assertEqual(value['pages_read'],2)
    def test_docx_reads_whole_paragraphs_across_formatting_runs(self):
        import zipfile
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w') as archive:
            archive.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Order IKA</w:t></w:r><w:r><w:t>1234</w:t></w:r></w:p><w:p><w:r><w:t>Second paragraph</w:t></w:r></w:p></w:body></w:document>')
        result=read_document(out.getvalue(),'case.docx','application/octet-stream')
        self.assertIn('Order IKA1234',result['text']);self.assertIn('Second paragraph',result['text'])
        self.assertEqual(result['unit'],'file')

    def test_unknown_encrypted_or_oversized_documents_do_not_pass_as_read(self):
        with self.assertRaises(DocumentError):read_document(b'data','file.exe','application/octet-stream')
        doc=pymupdf.open();doc.new_page()
        data=doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,user_pw='test',owner_pw='owner')
        with self.assertRaises(DocumentError):read_document(data,'locked.pdf','application/pdf')
        with self.assertRaises(DocumentError):read_document(b'a'*160001,'long.txt','text/plain')

class TestDocumentGate(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def test_successful_extraction_is_given_to_model_before_draft(self):
        ctx=self.gmail.contexts['t1'];ctx['attachments']=[{'message_id':'m1','index':0,'filename':'case.txt','mime_type':'text/plain'}]
        self.gmail.prepare_document_files=MagicMock(return_value=[{**ctx['attachments'][0],'data':b'Complete file: error E42'}])
        result=asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['action'],'draft_created')
        payload=self.runner.process_ticket.call_args.args[0]
        self.assertIn('error E42',payload['attachment_text'])
        self.assertEqual(payload['attachment_readings'][0]['status'],'read')
    def test_unsupported_attachment_is_marked_and_customer_text_can_be_answered(self):
        ctx=self.gmail.contexts['t1'];ctx['attachments']=[{'message_id':'m1','index':0,'filename':'case.exe','mime_type':'application/octet-stream'}]
        self.gmail.prepare_document_files=MagicMock(return_value=[{**ctx['attachments'][0],'data':b'not readable'}])
        result=asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['action'],'draft_created')
        ctx=self.runner.process_ticket.call_args.args[0]
        self.assertEqual(ctx['attachment_readings'][0]['status'],'unsupported')
        self.assertEqual(ctx['attachment_text'],'')
        self.assertEqual(ctx['attachments'],[])
    def test_previews_require_auth_and_active_documents_are_not_embedded(self):
        self.gmail.read_workbench_attachment=MagicMock(return_value={'data':b'Hello from a text file','filename':'case.txt','mime_type':'text/plain'})
        path='/review/threads/t1/messages/m1/attachments/0/preview'
        self.assertEqual(self.client.get(path).status_code,401)
        response=self.client.get(path,headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200);self.assertEqual(response.json()['text'],'Hello from a text file')
        self.gmail.read_workbench_attachment.return_value={'data':b'<script>evil()</script>','filename':'case.html','mime_type':'text/html'}
        response=self.client.get(path,headers=test_api.HEADERS)
        self.assertEqual(response.json()['kind'],'text')
        # HTML is displayed through textContent by the UI, never as an executable document.
        self.gmail.send_review_draft.assert_not_called()

    def test_existing_draft_survives_partial_attachment_read_without_regeneration(self):
        ctx=self.gmail.contexts['t1'];ctx['attachments']=[{'message_id':'m1','index':0,'filename':'case.txt','mime_type':'text/plain'}]
        self.gmail.find_workbench_draft=MagicMock(return_value={**self.data,'attachments_processed':False})
        self.gmail.prepare_document_files=MagicMock(return_value=[{**ctx['attachments'][0],'data':b'Original file content'}])
        result=asyncio.run(main.handle_thread('t1',workbench_prepare=True,expected_message_id='m-t1'))
        self.assertEqual(result['action'],'draft_available')
        self.gmail.update_review_draft.assert_not_called()
        self.runner.process_ticket.assert_not_called()
