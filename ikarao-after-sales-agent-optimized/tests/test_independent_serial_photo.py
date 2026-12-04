"""Independent regression for the Echo Tab evidence-only follow-up."""
import asyncio,json,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import test_api
from app import main
from app.quick_reply import first_reply,pending_serial_photo
from app.workbench_features import extract_candidates
from app.profile_records import normalize
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult

def context(body='Photos of the S/N attached.'):
    photo={'filename':'label.jpg','mime_type':'image/jpeg','message_id':'photo','index':0}
    return {'thread_id':'independent-echo','subject':'Re: Echo Tab','reply_language':'auto',
        'sender':'buyer@example.test','sender_email':'buyer@example.test','attachments':[],
        'turns':[{'id':'question','role':'customer','sender':'buyer@example.test','body':'My Break X1 does not show Echo in Mic mode. How do I adjust it?'},
                 {'id':'ask','role':'support','is_support':True,'sender':'support@ikarao.com','body':'Please send a photo of the serial-number label.\n\n发件人：客服团队\n主题：Echo Tab'},
                 {'id':'photo','role':'customer','sender':'buyer@example.test','body':body,'attachments':[photo]}],
        'attachment_readings':[{**photo,'status':'retryable_error','retryable':True}]}

class IndependentSerialPhoto(unittest.TestCase):
    def test_first_reply_acknowledges_evidence_without_reasking_the_known_issue(self):
        for text in ['Photos of the S/N attached.','I have attached a picture with the serial number.']:
            with self.subTest(text=text):
                c=context(text);r=first_reply(c)
                self.assertEqual(r['language'],'en');self.assertIn('photo',r['body'].lower())
                self.assertNotRegex(r['body'],r'[一-鿿]|\?');self.assertNotIn('describe what happens',r['body'].lower())
                self.assertFalse([e for e in extract_candidates(c) if e['field']=='serial_number'])

    def test_automatic_photo_word_is_removed_while_manual_serial_survives(self):
        auto={'id':'old-auto','serial_number':'attached','sources':{'serial_number':{'method':'customer_mail'}}}
        manual={'id':'manual','serial_number':'CUSTOM12345','locked_fields':['serial_number'],'sources':{'serial_number':{'method':'manual'}}}
        result=normalize({'fields':{},'purchases':[auto,manual]})
        records=result['purchases']+result['product_clues']
        self.assertFalse(any(r.get('serial_number')=='attached' for r in records))
        self.assertTrue(any(r.get('serial_number')=='CUSTOM12345' for r in records))

    def test_other_requests_and_missing_images_cannot_be_swallowed_as_photo_receipt(self):
        c=context('Photos of the S/N attached. Also, can I use a TV?')
        self.assertFalse(pending_serial_photo(c,c['turns'][-1]))
        c=context();c['turns'][-1]['attachments']=[];c['attachment_readings']=[]
        self.assertFalse(pending_serial_photo(c,c['turns'][-1]))

class IndependentPhotoAgent(unittest.TestCase):
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown
    def test_timeout_and_fabricated_sn_do_not_escape_into_a_photo_receipt(self):
        for failure in [False,True]:
            p=SimpleNamespace(provider_name='mock',supports_images=False,generate_with_tools=AsyncMock(
                side_effect=TimeoutError() if failure else None,
                return_value=LLMGenerationResult(json.dumps({'draft_reply':'I read your photo: the SN is INVENTED999. Please send it again.','status_label':'AI-Draft-Ready'}),'mock','mock',[],[])))
            inquiry={'models':['Break X1'],'status':'identified','resolution_status':'resolved','source_message_ids':['question'],'issue':'Mic mode has no Echo'}
            with patch('app.inquiry_resolution.resolve',AsyncMock(return_value=inquiry)),patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
                r=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=p).process_ticket(context()))
            self.assertFalse(r['processing_error']);self.assertIn('Break X1',r['draft_reply']);self.assertIn('photo',r['draft_reply'])
            self.assertNotRegex(r['draft_reply'],r'INVENTED|read your|send it again|[一-鿿]');self.assertNotIn('?',r['draft_reply'])
