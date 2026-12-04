"""Conversation consultation models are independent of ownership and orders."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import test_api
import test_workbench
from app import customer_inquiry as inquiry,customer_profiles as profiles,feature_routes,main
from app.workbench_features import FeatureStore,FeatureConflict


class InquiryRecords(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=FeatureStore(Path(self.tmp.name)/'features.db','support@example.com')
    def tearDown(self):self.tmp.cleanup()
    def view(self,*bodies,thread='t1',email='buyer@example.com'):
        return {'thread_id':thread,'turns':[{'id':'m'+str(i),'sender':email,'body':body,'role':'customer'} for i,body in enumerate(bodies)]}
    def ensure(self,*bodies,**kwargs):
        view=self.view(*bodies,**kwargs);return inquiry.ensure(self.s,view,kwargs.get('email','buyer@example.com'))
    def test_presales_model_is_saved_without_purchase_order_or_sn(self):
        view=self.view('I am interested in buying Shell S2. What formats can it play?')
        profiles.ingest(view,s=self.s);value=inquiry.read(self.s,'t1','buyer@example.com')
        self.assertEqual(value['models'],['Shell S2']);self.assertEqual(self.s.customer('buyer@example.com')['purchases'],[])
    def test_own_one_product_ask_about_another_does_not_rewrite_purchase(self):
        self.s.put_customer('buyer@example.com',{'fields':{'product':'Break X1'},'sources':{'product':{'method':'manual'}},'purchases':[]},0)
        value=self.ensure('I own Break X1. Does Shell S2 have HDMI output?')
        self.assertEqual(value['models'],['Shell S2']);self.assertEqual(self.s.customer('buyer@example.com')['fields']['product'],'Break X1')
    def test_comparison_keeps_parallel_models_without_ownership(self):
        value=self.ensure('Compare Shell S1 vs Break X2. Which is suitable?')
        self.assertEqual(value['models'],['Shell S1','Break X2']);self.assertEqual(value['status'],'comparison')
        self.assertEqual(self.s.customer('buyer@example.com')['purchase_count'],None)
    def test_latest_customer_model_wins_and_bare_followup_uses_same_conversation(self):
        value=self.ensure('My Shell S1 has an issue.','New question: how does Break X2 HDMI work?')
        self.assertEqual(value['models'],['Break X2']);self.assertEqual(value['source']['message_id'],'m1')
        value=self.ensure('My Shell S1 has an issue.','New question: how does Break X2 HDMI work?','Can I connect a television?')
        self.assertEqual(value['models'],['Break X2']);self.assertEqual(value['source']['method'],'same_conversation_customer_context')
    def test_support_recommendation_signature_and_quotation_do_not_set_query_model(self):
        view=self.view('My Shell S1 needs help.','How can I try again?\n\n-- \nBreak X1\n\nOn Tuesday, Support wrote:\nTry Break X2.')
        view['turns'].insert(1,{'id':'support','role':'support','sender':'support@example.com','body':'We recommend Break X2.'})
        value=inquiry.ensure(self.s,view,'buyer@example.com');self.assertEqual(value['models'],['Shell S1'])
    def test_new_unknown_topic_does_not_reuse_old_device(self):
        self.assertEqual(self.ensure('My Shell S1 needs help.','A new question about a different device, but I do not know its model.')['models'],[])
    def test_different_threads_and_customer_identities_are_isolated(self):
        self.ensure('Question about Shell S1.',thread='t1');self.ensure('Question about Break X2.',thread='t2')
        self.ensure('Question about M29B.',thread='t1',email='other@example.com')
        self.assertEqual(inquiry.read(self.s,'t1','buyer@example.com')['models'],['Shell S1'])
        self.assertEqual(inquiry.read(self.s,'t2','buyer@example.com')['models'],['Break X2'])
        self.assertEqual(inquiry.read(self.s,'t1','other@example.com')['models'],['M29B'])
    def test_repeated_selection_does_not_increment_revision(self):
        one=self.ensure('Question about Shell S1.');two=self.ensure('Question about Shell S1.')
        self.assertEqual(one,two)
    def test_manual_correction_and_clear_survive_same_turn_and_retains_old_profile(self):
        value=self.ensure('Question about Shell S1.');customer=self.s.customer('buyer@example.com')
        saved=profiles.manual_save(self.s,'buyer@example.com',{'product':'OLD MANUAL PRODUCT'},[],customer['revision'],'Staff','t1',{'revision':value['revision'],'models':['Break X2']})
        self.assertEqual(self.ensure('Question about Shell S1.')['models'],['Break X2'])
        profiles.manual_save(self.s,'buyer@example.com',{},[],saved['revision'],'Staff','t1',{'revision':saved['inquiry']['revision'],'models':[]})
        self.assertEqual(self.ensure('Question about Shell S1.')['models'],[])
        self.assertEqual(self.s.customer('buyer@example.com')['fields']['product'],'OLD MANUAL PRODUCT')
    def test_new_explicit_customer_topic_updates_inquiry_and_keeps_manual_history(self):
        value=self.ensure('Question about Shell S1.')
        profiles.manual_save(self.s,'buyer@example.com',{},[],0,'Staff','t1',{'revision':value['revision'],'models':['Break X1']})
        updated=self.ensure('Question about Shell S1.','New question about M29B: what charging voltage?')
        self.assertEqual(updated['models'],['M29B']);self.assertFalse(updated['manual'])
        self.assertTrue(any(h['models']==['Break X1'] and h['manual'] for h in updated['history']))
    def test_inquiry_conflict_does_not_partially_save_customer_changes(self):
        value=self.ensure('Question about Shell S1.')
        with self.assertRaises(FeatureConflict):profiles.manual_save(self.s,'buyer@example.com',{'phone':'must-not-save'},[],0,'Staff','t1',{'revision':value['revision']-1,'models':['Break X2']})
        self.assertNotIn('phone',self.s.customer('buyer@example.com')['fields'])
    def test_explicit_hardware_code_qualifies_model(self):
        self.assertEqual(self.ensure('Break X1 WBT1032: does HDMI work?')['models'],['Break X1 WBT1032'])
    def test_explicit_accessory_consultation_does_not_reduce_to_speaker_model(self):
        models=self.ensure('What length is the Break X1 Power Cable?')['models']
        self.assertEqual(models,['Break X1 Power Cable'])
    def test_compact_summary_has_only_current_customer_nonempty_values_not_old_profile_or_erp(self):
        profile={'fields':{'phone':'OLD-PHONE','serial_number':'ERP-ONLY'},'purchases':[{'order_number':'OLD-ORDER','serial_number':'ERP-SN','erp_link_id':'old'}]}
        view=self.view('What can Shell S2 do?');value=inquiry.ensure(self.s,view,'buyer@example.com')
        summary,_=inquiry.product_summary(view,'buyer@example.com',value,profile,self.s.mailbox)
        self.assertEqual(summary,{'product':'Shell S2'})
    def test_signature_and_quoted_fields_are_not_main_summary_customer_values(self):
        view=self.view('Please help.\n\nThank you,\nBuyer\nBreak X1 enthusiast\nPhone: +1 555 000 1111\n\nOn Tuesday, Support wrote:\nOrder IKA1001\nSN: WRONG123')
        value=inquiry.ensure(self.s,view,'buyer@example.com');summary,_=inquiry.product_summary(view,'buyer@example.com',value,self.read_profile(),self.s.mailbox)
        self.assertEqual(summary,{})
    def read_profile(self):return self.s.customer('buyer@example.com')
    def test_readable_current_attachment_adds_explicit_fields_but_not_merchant_phone(self):
        view=self.view('My receipt is attached. Please help with this device.')
        profiles.ingest_enriched({**view,'attachment_readings':[{'message_id':'m0','filename':'receipt.txt','engine':'text','status':'read',
            'text':'Order IKA1001\nProduct: Shell S1\nSN: DEVICE111\nPhone: +1 555 000 1111'}]},self.s)
        value=inquiry.ensure(self.s,view,'buyer@example.com');summary,_,sources=inquiry.product_summary(view,'buyer@example.com',value,self.read_profile(),self.s.mailbox,True)
        self.assertEqual(value['models'],['Shell S1']);self.assertEqual(summary['serial_number'],'DEVICE111');self.assertEqual(summary['order_number'],'IKA1001')
        self.assertNotIn('phone',summary);self.assertEqual(sources['serial_number']['reading_status'],'read')
    def test_failed_or_uncertain_ocr_stays_out_of_current_summary(self):
        for state,confidence in [('failed',None),('read',.4),('read',None)]:
            view=self.view('Please help with the attached device information.',thread='uncertain-'+str(confidence)+state)
            profiles.ingest_enriched({**view,'attachment_readings':[{'message_id':'m0','filename':'scan.png','engine':'apple-vision','status':state,'confidence':confidence,
                'text':'Product: Shell S1\nSN: UNCERTAIN111'}]},self.s)
            value=inquiry.ensure(self.s,view,'buyer@example.com');summary,_=inquiry.product_summary(view,'buyer@example.com',value,self.read_profile(),self.s.mailbox)
            self.assertEqual(summary,{})
    def test_explicit_staff_fill_is_visible_in_current_inquiry_and_keeps_source(self):
        view=self.view('Question about Shell S2.');value=inquiry.ensure(self.s,view,'buyer@example.com')
        profiles.manual_save(self.s,'buyer@example.com',{'serial_number':'MANUAL111','phone':'1234567'},[],0,'Staff','t1')
        summary,_,sources=inquiry.product_summary(view,'buyer@example.com',value,self.read_profile(),self.s.mailbox,True)
        self.assertEqual(summary['serial_number'],'MANUAL111');self.assertEqual(summary['phone'],'1234567')
        self.assertEqual(sources['serial_number']['method'],'manual')
    def test_other_thread_read_attachment_does_not_fill_this_query(self):
        other=self.view('Attached device.',thread='old')
        profiles.ingest_enriched({**other,'attachment_readings':[{'message_id':'m0','filename':'old.txt','engine':'text','status':'read','text':'Product: Shell S1\nSN: OTHERTHREAD111'}]},self.s)
        view=self.view('A new question about Break X2.',thread='new');value=inquiry.ensure(self.s,view,'buyer@example.com')
        summary,_=inquiry.product_summary(view,'buyer@example.com',value,self.read_profile(),self.s.mailbox)
        self.assertEqual(summary,{'product':'Break X2'})
    def test_same_manual_value_and_clear_are_rescoped_for_new_topic(self):
        for value in ('MANUAL111',''):
            with self.subTest(value=value):
                view=self.view('Question about Shell S1.')
                inquiry.ensure(self.s,view,'buyer@example.com')
                p=self.read_profile()
                profiles.manual_save(self.s,'buyer@example.com',{'serial_number':value},[],p['revision'],'Staff','t1')
                changed=self.view('New question: my Break X2, SN: CUSTOMER222 needs help.')
                topic=inquiry.ensure(self.s,changed,'buyer@example.com');p=self.read_profile()
                profiles.manual_save(self.s,'buyer@example.com',{'serial_number':value},[],p['revision'],'Staff','t1',inquiry_revision=topic['revision'])
                saved=self.read_profile();source=saved['sources']['serial_number']
                self.assertEqual(source['inquiry_models'],['Break X2'])
                self.assertIn('serial_number',saved['locked_fields'])
                summary,_=inquiry.product_summary(changed,'buyer@example.com',topic,saved,self.s.mailbox)
                self.assertEqual(summary.get('serial_number',''),value)


class InquiryAPI(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def test_profile_get_and_atomic_put_carry_independent_inquiry_revision(self):
        self.data['turns'][0].update(id='m1',body='Compare Shell S1 vs Break X2.')
        response=self.client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200,response.text);value=response.json()
        self.assertEqual(value['inquiry']['models'],['Shell S1','Break X2'])
        payload={'email':value['email'],'revision':value['profile']['revision'],'confirmed':True,'fields':{'phone':'1234567'},
                 'purchases':[{'id':r['id']} for r in value['profile']['purchases']],
                 'inquiry':{'revision':value['inquiry']['revision'],'models':['M29B']}}
        saved=self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json=payload)
        self.assertEqual(saved.status_code,200,saved.text);self.assertEqual(saved.json()['inquiry']['models'],['M29B'])
        self.assertNotIn('product',saved.json()['fields'])
        self.assertEqual(self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json=payload).status_code,409)
    def test_sn_only_edit_rejects_changed_topic_even_if_customer_revision_is_unchanged(self):
        self.data['turns'][0].update(id='m1',body='Question about Shell S1.')
        initial=self.client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS).json()
        self.data['turns'].append({'id':'m2','sender':'alex@example.com','body':'A new question about another device. I do not know its model.'})
        payload={'email':'alex@example.com','revision':initial['profile']['revision'],'inquiry_revision':initial['inquiry']['revision'],
                 'confirmed':True,'fields':{'serial_number':'MUSTNOTSAVE'},'purchases':[{'id':r['id']} for r in initial['profile']['purchases']]}
        response=self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json=payload)
        self.assertEqual(response.status_code,409,response.text)
        self.assertNotIn('serial_number',feature_routes.store().customer('alex@example.com')['fields'])
    def test_current_device_edit_requires_inquiry_snapshot_without_model_edit(self):
        response=self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,
             json={'email':'alex@example.com','revision':0,'confirmed':True,'fields':{'serial_number':'NOSNAPSHOT'},'purchases':[]})
        self.assertEqual(response.status_code,422)


class InquiryAgent(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown
    def test_actual_prompt_and_knowledge_use_consulted_model_not_manual_purchase(self):
        test_api.TestAPI.ready(self)
        from app.agent_runner import AfterSalesAgentRunner
        from app.product_knowledge import KnowledgeStore
        from app.llm_providers import LLMGenerationResult
        kb=KnowledgeStore(Path(self.tmp.name)/'kb.db',self.settings.support_email)
        for name,voltage,filename in [('Break X1','12 V','a.txt'),('Shell S2','24 V','b.txt')]:
            src=kb.import_source(('Charging voltage '+voltage).encode(),filename,'Admin',name);kb.activate(src['id'],src['revision'],True,'Admin')
        s=feature_routes.store();profiles.manual_save(s,'buyer@example.com',{'product':'Break X1'},[],0,'Staff','t1')
        captured=[]
        async def generate(**kw):
            captured.append(kw['user_prompt']);return LLMGenerationResult(json.dumps({'status_label':'AI-Draft-Ready','draft_reply':'Hello, the available Shell S2 charging specification is 24 V.'}),'fake','fake',[],[])
        provider=SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=generate)
        erp={'status':'ready','orders':[{'id':'old','order_number':'IKA1001','items':[{'product_mapping':{'status':'matched','model':'Break X1'}}]}]}
        with patch('app.product_knowledge.store',return_value=kb),patch('app.customer_erp.prepare',AsyncMock(return_value=erp)):
            result=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=provider).process_ticket({'thread_id':'t1','turns':[{'id':'m1','role':'customer','sender':'buyer@example.com','body':'I own Break X1. What charging voltage does Shell S2 use?'}]}))
        self.assertEqual(result['inquiry_devices'],['Shell S2'])
        self.assertTrue(any(r['value']=='Charging voltage 24 V' for r in result['knowledge_references']))
        self.assertFalse(any('12 V' in r['value'] for r in result['knowledge_references']))
        self.assertEqual(result['erp_evidence']['orders'],[]);self.assertEqual(s.customer('buyer@example.com')['fields']['product'],'Break X1')
