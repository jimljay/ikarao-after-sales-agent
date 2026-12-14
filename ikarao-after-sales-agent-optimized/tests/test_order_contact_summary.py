"""Customer-contact and order headers from scoped mail, independent of drafts or AI output."""
import re
import tempfile
import unittest
from pathlib import Path

import test_api
import test_workbench
from app import customer_inquiry as ci,customer_profiles as profiles
from app.workbench_features import extract_candidates,FeatureStore

BOX='support@example.test'
BUYER='buyer@example.test'
TOPIC='Re: Order #IKA81234 confirmed'
CALL='202-555-0143'
SHIP='202-555-0172'
def turn(mid,body,subject=TOPIC,sender=BUYER):
    return dict(id=mid,body=body,subject=subject,sender=sender,role='customer')

class OrderContact(unittest.TestCase):
    def values(self,turns,profile=None,subject=TOPIC):
        view={'thread_id':'thread','turns':turns,'subject':subject}
        inquiry={'models':[],'latest_message_id':turns[-1]['id'],'relevant_facts':[]}
        return ci.product_summary(view,BUYER,inquiry,profile or {},BOX,True)
    def test_explicit_contact_and_recipient_have_distinct_roles(self):
        for lead in ['Please call me at ','You can reach me on ','My callback number is ']:
            a=turn('a',lead+CALL+' ASAP.')
            b=turn('b',"Ship to my son at the new shipping address:\nRecipient\n- "+SHIP+"\n\nBest regards,\nBuyer\n"+CALL)
            summary,amb,src=self.values([a,b])
            self.assertEqual((summary.get('order_number'),summary.get('phone')),('IKA81234',CALL))
            self.assertEqual(amb,[])
            self.assertEqual((src['order_number']['method'],src['order_number']['message_id']),('customer_subject','b'))
            self.assertEqual((src['phone']['contact_role'],src['phone']['message_id']),('callback','a'))
    def test_other_phone_and_order_contexts(self):
        for body in ["My son's phone: "+SHIP,"Ship to the new shipping address:\nPerson\nPhone: "+SHIP,
                     "Please call the carrier at "+SHIP,"Do not call me at "+CALL,
                     "Could you call my son at "+SHIP,"> Please call me at "+CALL]:
            s,_,_=self.values([turn('x',body)])
            self.assertNotIn('phone',s,body)
        wrong=turn('1','Please call me at '+SHIP,sender='other@example.test')
        self.assertFalse(self.values([wrong,turn('2','Please help.')])[0])
        self.assertFalse([c for c in extract_candidates({'turns':[turn('x','> Please call me at '+CALL)]})
                          if c['field']=='phone'])
        for body,subject,want in [
            ('Please help cancel it.','Re: Order Return Request #IKA72891','IKA72891'),
            ('This is about my order IKA33990.',TOPIC,'IKA33990'),
            ('I have another order and need assistance.',TOPIC,None),
            ('Before I buy, what is the difference?',TOPIC,None),
            ('Please help.','Re: Order #IKA33990 or IKA81234',None)]:
            s,_,_=self.values([turn('x',body,subject)])
            self.assertEqual(s.get('order_number'),want)
    def test_manual_clear_conflict_and_idempotent_history(self):
        a=turn('a','Please call me at '+CALL)
        b=turn('b','Please contact me on (202) 555-0143.')
        s,amb,_=self.values([a,b])
        self.assertEqual(re.sub(r'\D','',s['phone']),'2025550143')
        self.assertNotIn('phone',amb)
        c=turn('c','Please call me at '+SHIP)
        s,amb,_=self.values([a,b,c])
        self.assertNotIn('phone',s);self.assertIn('phone',amb)
        manual={'fields':{'phone':'','order_number':'MANUAL'},'sources':{
            k:{'method':'manual','thread_id':'thread','inquiry_models':[]} for k in ('phone','order_number')}}
        s,_,_=self.values([a,b],manual)
        self.assertEqual(s.get('order_number'),'MANUAL')
        self.assertNotIn('phone',s)
        with tempfile.TemporaryDirectory() as tmp:
            store=FeatureStore(Path(tmp)/'records.db',BOX)
            view={'thread_id':'thread','turns':[a,b]}
            profiles.ingest(view,None,store)
            p=store.customer(BUYER)
            self.assertEqual(p['fields']['phone'],CALL)
            self.assertTrue(any(x.get('order_number')=='IKA81234' for x in p['purchases']))
            profiles.ingest(view,None,store)
            self.assertEqual(p['revision'],store.customer(BUYER)['revision'])

    def test_recipient_address_blocks_with_variations(self):
        for lead in ("Delivery address for my daughter:", "My son's address:\n", "Shipping address:"):
            following=turn('next',lead+'\nCase Recipient\nPhone: '+SHIP)
            with self.subTest(lead=lead):
                alone,_,_=self.values([following])
                self.assertNotIn('phone',alone)
                first=turn('original','Please call me back at '+CALL)
                both,amb,src=self.values([first,following])
                self.assertEqual(both['phone'],CALL)
                self.assertNotIn('phone',amb)
                self.assertEqual(src['phone']['message_id'],'original')

    def test_old_mirror_with_subject_only_on_thread(self):
        message=turn('x','Please help cancel it.')
        message.pop('subject')
        with tempfile.TemporaryDirectory() as tmp:
            store=FeatureStore(Path(tmp)/'records.db',BOX)
            view={'thread_id':'thread','subject':TOPIC,'turns':[message]}
            profiles.ingest(view,None,store)
            self.assertTrue(any(p.get('order_number')=='IKA81234' for p in store.customer(BUYER)['purchases']))
            self.assertEqual(self.values([message])[0].get('order_number'),'IKA81234')

class ContactRoute(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def test_selected_inbound_api_reads_updated_summary(self):
        a=self.data['turns'][0]
        a.update(id='m1',body='Please call me at '+CALL+' ASAP.',subject=TOPIC)
        path='/review/threads/t1/customer-profile'
        first=self.client.get(path,headers=test_api.HEADERS)
        self.assertEqual(first.status_code,200)
        self.assertEqual(first.json()['profile']['product_summary'].get('order_number'),'IKA81234')
        self.data['turns'].append({**a,'id':'m2','body':"Here is my son's address:\nRecipient:\nPhone: "+SHIP+
                                  "\n\nThank you,\nBuyer\n"+CALL})
        second=self.client.get(path,headers=test_api.HEADERS)
        self.assertEqual(second.status_code,200)
        data=second.json()
        self.assertEqual((data['inquiry']['latest_message_id'],data['profile']['product_summary']['phone']),('m2',CALL))
