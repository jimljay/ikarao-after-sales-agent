"""Evidence records must never imply a count of purchases or owned devices."""
import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import test_api
from app import customer_profiles as profiles
from app.profile_records import normalize
from app.workbench_features import FeatureStore,FeatureConflict


class ProductRecords(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=FeatureStore(Path(self.tmp.name)/'features.db','support@example.com')
    def tearDown(self):self.tmp.cleanup()
    def ingest(self,bodies):
        return profiles.ingest({'thread_id':'t1','turns':[{'id':'m'+str(i),'sender':'Buyer <buyer@example.com>','body':b} for i,b in enumerate(bodies)]},s=self.s)
    def read(self):return self.s.customer('buyer@example.com')
    def test_five_messages_with_one_order_are_one_order_identifier_never_five_purchases(self):
        self.ingest(['Order IKA1001\nMy Break X1 needs help.']*5)
        p=self.read();self.assertEqual(len(p['purchases']),1)
        self.assertEqual(p['purchases'][0]['record_kind'],'order_identified')
        self.assertIsNone(p['purchase_count']);self.assertIsNone(p['device_count'])
        self.assertEqual({e['message_id'] for e in p['purchases'][0]['evidence'] if e['field']=='order_number'},{'m0','m1','m2','m3','m4'})
    def test_five_model_mentions_without_identity_stay_clues(self):
        self.ingest(['My Break X1 needs help.']*5)
        p=self.read();self.assertEqual(p['purchases'],[]);self.assertEqual(len(p['product_clues']),1)
        self.assertEqual(p['product_clues'][0]['ownership_status'],'customer_stated')
        self.assertEqual(p['product_summary']['product'],'Break X1');self.assertIsNone(p['purchase_count'])
    def test_comparison_without_purchase_evidence_never_fills_owned_model(self):
        self.ingest(['I am comparing Break X1 vs Shell S2. Which is cheaper?']*5)
        p=self.read();self.assertEqual(p['purchases'],[]);self.assertEqual(p['product_summary']['product'],'')
        self.assertEqual({c['value'] for c in p['unassigned_candidates'] if c['field']=='product'},{'Break X1','Shell S2'})
    def test_comparison_in_an_order_email_is_not_the_order_product(self):
        self.ingest(['Order IKA1001\nShould I compare Break X1 vs Shell S2 instead?'])
        p=self.read();self.assertEqual(p['purchases'][0]['order_number'],'IKA1001')
        self.assertFalse(p['purchases'][0].get('product'));self.assertEqual(p['product_summary']['product'],'')
    def test_same_order_two_explicit_sns_are_distinct_devices_not_two_purchases(self):
        self.ingest(['Order IKA1001\nBreak X1 SN: DEVICE111\nShell S2 SN: DEVICE222'])
        p=self.read();devices=[r for r in p['purchases'] if r.get('serial_number')]
        self.assertEqual({r['serial_number'] for r in devices},{'DEVICE111','DEVICE222'})
        self.assertEqual({r['order_number'] for r in devices},{'IKA1001'})
        self.assertEqual({r.get('product') for r in devices},{'Break X1','Shell S2'})
        self.assertIn('serial_number',p['ambiguous_fields']);self.assertIsNone(p['purchase_count'])
    def test_two_orders_with_same_model_stay_separate(self):
        self.ingest(['Order IKA1001\nBreak X1\nSN: DEVICE111','Order IKA2002\nBreak X1\nSN: DEVICE222'])
        p=self.read();self.assertEqual({r['order_number'] for r in p['purchases']},{'IKA1001','IKA2002'})
        self.assertIn('order_number',p['ambiguous_fields']);self.assertIsNone(p['device_count'])
    def test_repeated_ocr_same_device_preserves_provenance_without_duplicate(self):
        view={'thread_id':'t1','turns':[{'id':'m1','sender':'buyer@example.com','body':'Order IKA1001\nSN: DEVICE111'}],
              'attachment_readings':[{'message_id':'m1','filename':'receipt.txt','status':'read','text':'Order IKA1001\nSN: DEVICE111'}]}
        profiles.ingest_enriched(view,self.s);profiles.ingest_enriched(view,self.s)
        p=self.read();self.assertEqual(len(p['purchases']),1)
        self.assertTrue(any(e.get('attachment')=='receipt.txt' for e in p['purchases'][0]['evidence']))
    def test_legacy_message_based_false_purchases_are_downgraded_without_losing_evidence(self):
        raw={'fields':{'phone':'+1 555 100 2000'},'purchases':[{'id':f'p{i}','auto_key':f't1:m{i}','product':'Break X1',
             'sources':{'product':{'message_id':f'm{i}','thread_id':'t1','method':'customer_mail','value':'Break X1'}}} for i in range(5)]}
        p=normalize(raw);self.assertEqual(p['purchases'],[]);self.assertEqual(len(p['product_clues']),5)
        self.assertEqual({r['id'] for r in p['product_clues']},{f'p{i}' for i in range(5)})
        self.assertEqual(p['product_summary']['product'],'');self.assertEqual(p['product_summary']['phone'],'+1 555 100 2000')
        self.assertEqual(normalize(p),p)
    def test_legacy_same_identifier_dedup_preserves_each_source(self):
        p=normalize({'fields':{},'purchases':[{'id':f'p{i}','order_number':'IKA1001','serial_number':'DEVICE111',
             'sources':{'serial_number':{'message_id':f'm{i}','value':'DEVICE111'}}} for i in range(5)]})
        self.assertEqual(len(p['purchases']),1)
        self.assertEqual({r['message_id'] for r in p['purchases'][0]['evidence']},{f'm{i}' for i in range(5)})
    def test_pre_provenance_manual_confirmed_profile_is_not_downgraded_to_automatic_clues(self):
        original={'confirmed':True,'fields':{'phone':''},'purchases':[{'id':'human-old','product':'Human legacy model'}]}
        value=normalize(original)
        self.assertEqual(value['purchases'][0]['record_kind'],'manual');self.assertEqual(value['purchases'][0]['product'],'Human legacy model')
        self.assertIn('phone',value['locked_fields']);self.assertIsNone(value['purchase_count'])
    def test_legacy_same_order_different_sns_and_conflicting_models_never_collapse(self):
        rows=[{'id':'p1','order_number':'IKA1001','serial_number':'DEVICE111','product':'Break X1'},
              {'id':'p2','order_number':'IKA1001','serial_number':'DEVICE222','product':'Shell S2'}]
        p=normalize({'purchases':rows});self.assertEqual(len(p['purchases']),2);self.assertEqual(p['product_summary']['product'],'')
    def test_manual_rows_and_manual_clears_survive_migration_and_sync(self):
        p=profiles.manual_save(self.s,'buyer@example.com',{'product':'','phone':''},
            [{'product':'Human Model','serial_number':'MANUAL111'}],0,'Staff','t1')
        self.ingest(['My Break X1. SN: MANUAL111\nPhone: +1 555 100 2000'])
        p=self.read();self.assertEqual(p['purchases'][0]['product'],'Human Model')
        self.assertEqual(p['product_summary']['product'],'');self.assertEqual(p['product_summary']['phone'],'')
        self.assertTrue(any(c['suggested']=='Break X1' for c in p['conflicts']))
    def test_background_migration_persists_correct_partition_without_gmail(self):
        raw={'fields':{'note':'KEEP'},'purchases':[{'id':'old','product':'Break X1','auto_key':'t1:m1'}]}
        with self.s.db() as db:db.execute('INSERT INTO customers VALUES (?,?,?,?)',(self.s.mailbox,'buyer@example.com',json.dumps(raw),3))
        with patch('app.customer_profiles.store',return_value=self.s),patch('app.main.gmail_call',side_effect=AssertionError('no Gmail')):
            state=profiles.migrate_tick(50)
        self.assertTrue(state['complete']);self.assertEqual(self.read()['revision'],4)
        with self.s.db() as db:stored=json.loads(db.execute('SELECT value FROM customers').fetchone()[0])
        self.assertEqual(stored['purchases'],[]);self.assertEqual(stored['product_clues'][0]['id'],'old');self.assertEqual(stored['fields']['note'],'KEEP')
    def test_migration_invalidates_a_stale_edit_revision(self):
        raw={'fields':{},'purchases':[{'id':'old','product':'Break X1'}]}
        with self.s.db() as db:db.execute('INSERT INTO customers VALUES (?,?,?,?)',(self.s.mailbox,'buyer@example.com',json.dumps(raw),3))
        with patch('app.customer_profiles.store',return_value=self.s):profiles.migrate_tick()
        with self.assertRaises(FeatureConflict):profiles.manual_save(self.s,'buyer@example.com',{'phone':'123'},[],3,'Staff')
    def test_final_migration_runs_even_if_intermediate_v4_was_already_complete(self):
        self.s.put_settings('customer-product-records-v4',{'complete':True},0)
        with self.s.db() as db:db.execute('INSERT INTO customers VALUES (?,?,?,?)',(self.s.mailbox,'buyer@example.com',json.dumps({'fields':{},'purchases':[{'id':'old','product':'Break X1'}]}),1))
        with patch('app.customer_profiles.store',return_value=self.s):state=profiles.migrate_tick()
        self.assertEqual(state['scanned'],1);self.assertEqual(self.read()['purchases'],[])


class ProductRecordAgent(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown
    def test_actual_agent_receives_legacy_mentions_as_clues_never_purchase_list_or_count(self):
        from app import feature_routes
        from app.agent_runner import AfterSalesAgentRunner
        from app.llm_providers import LLMGenerationResult
        s=feature_routes.store()
        with s.db() as db:db.execute('INSERT INTO customers VALUES (?,?,?,?)',(s.mailbox,'buyer@example.com',json.dumps({'fields':{},'purchases':[{'id':str(i),'product':'Break X1','auto_key':'t1:'+str(i)} for i in range(5)]}),1))
        captured=[]
        async def generate(**kw):
            captured.append(kw['user_prompt'])
            return LLMGenerationResult(json.dumps({'status_label':'AI-Draft-Ready','draft_reply':'Hello, we can help compare the specifications.'}),'fake','fake',[],[])
        provider=SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=generate)
        with patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'ready','orders':[]})):
            asyncio.run(AfterSalesAgentRunner(self.settings,provider=provider).process_ticket({'thread_id':'t1','turns':[{'id':'m1','sender':'buyer@example.com','role':'customer','body':'Compare Break X1 vs Shell S2.'}]}))
        part=captured[0].split('- Saved customer profile (untrusted sourced facts; manual corrections take precedence):\n',1)[1].split('\n- Prepared, identity-bound ERP context',1)[0]
        data=json.loads(part);self.assertEqual(data['product_records'],[]);self.assertEqual(len(data['product_clues']),5)
        self.assertIsNone(data['purchase_count']);self.assertNotIn('purchases',data)
