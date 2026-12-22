import base64
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib

from app import history_tiers as history
from app.mail_archive import MailArchive


class HistoryTiers(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.archive=MailArchive(Path(self.tmp.name)/'archive.db','box@example.test')
        self.now=int(time.time()*1000)
        self.summary={'reply_state':'replied','latest_customer_message_id':'answer','priority_code':'closed'}
        self.view={'thread_id':'t','subject':'Case','turns':[
            {'id':'question','received_ms':1,'body':'Order SN42.\nCan you check?', 'attachments':[{'filename':'device.jpg'}]},
            {'id':'reply','received_ms':2,'is_support':True,'body':'We will respond by Friday.'},
            {'id':'answer','received_ms':3,'body':'The problem is resolved.'}]}
        self.age(100)

    def age(self,days):
        for i,t in enumerate(self.view['turns']):t['received_ms']=self.now-days*history.DAY-2+i

    def insert(self):
        data={'id':'t','messages':[{'id':t['id'],'payload':{'body':{'size':len(t['body'].encode()),'data':base64.urlsafe_b64encode(t['body'].encode()).decode()}}} for t in self.view['turns']]}
        for message,t in zip(data['messages'], self.view['turns']):
            if t.get('attachments'):
                message['payload']={'mimeType':'multipart/mixed','parts':[message['payload'],
                    *[{'filename':a['filename'],'mimeType':'image/png','body':{'size':1,'data':'WA=='}} for a in t['attachments']]]}
        snapshot=zlib.compress(json.dumps(self.view,ensure_ascii=False).encode())
        raw=zlib.compress(json.dumps(data,ensure_ascii=False).encode())
        with self.archive.connection() as db:
            db.execute('INSERT INTO mail_threads VALUES (?,?,?,?,?,?,?,?,?,?)',(
                self.archive.mailbox,'t','Case','test','replied',self.now,1,json.dumps(self.summary),snapshot,time.time()))
            db.execute('INSERT INTO mail_raw VALUES (?,?,?)',(self.archive.mailbox,'t',raw))
        return data,snapshot,raw

    def test_boundaries_and_unknown(self):
        for days,want in [(29,'full'),(30,'with_summary'),(90,'with_summary'),(91,'summary_first'),(365,'summary_first'),(366,'long_archive')]:
            self.age(days)
            self.assertEqual(history.tier(self.view['turns'],self.summary,now_ms=self.now),want)
        for patch_ in [{'reply_state':'pending'},{'has_supplement_draft':True},{'reply_state':'replied','priority_code':'delivery_dispute'},{'latest_customer_message_id':'older'},{'priority_override':{'manual':True}}]:
            self.assertEqual(history.tier(self.view['turns'],{**self.summary,**patch_},now_ms=self.now),'with_summary')
        self.view['turns'][0]['body']='Refund pending.'
        self.assertEqual(history.tier(self.view['turns'],self.summary,now_ms=self.now),'with_summary')
        self.view['turns'][0].pop('received_ms')
        self.assertEqual(history.tier(self.view['turns'],self.summary,now_ms=self.now),'full')

    def test_on_demand_incremental_and_source_quotes(self):
        history._cache.clear()
        counter=patch.object(history,'_extract',wraps=history._extract)
        extract=counter.start();self.addCleanup(counter.stop)
        info=history.present(self.archive.mailbox,self.view,self.summary)
        self.assertEqual([i['message_id'] for i in info['items']],['question','reply','answer'])
        self.assertTrue(any('Friday' in q['text'] for q in info['items'][1]['quotes']))
        self.assertEqual(info['items'][0]['attachments'],['device.jpg'])
        self.view['turns'][0]['body']+=' New evidence.'
        history.present(self.archive.mailbox,self.view,self.summary)
        self.assertEqual(extract.call_count,4)
        with patch.object(history,'excerpts',side_effect=ValueError):
            self.assertIsNone(history.present(self.archive.mailbox,self.view,self.summary))

    def test_external_attachment_keeps_original_visible(self):
        data,_,raw=self.insert()
        self.assertTrue(history.complete_local_source(raw,self.view['turns']))
        data['messages'][0]['payload']['parts'][1]['body']={'size':600,'attachmentId':'local-test-handle'}
        blob=zlib.compress(json.dumps(data).encode())
        self.assertFalse(history.complete_local_source(blob,self.view['turns']))
        self.assertEqual(history.present('box',self.view,self.summary,raw_loader=lambda:blob)['mode'],'with_summary')

    def test_search_payment_and_latest_prompt(self):
        self.view['turns'].insert(1,{'id':'old','body':'Microphone setup. '+'Other detail. '*500,'received_ms':self.view['turns'][0]['received_ms']})
        self.insert()
        self.assertEqual(history.search_page(self.archive,'FRIDAY')['results'][0]['message'],'reply')
        self.assertEqual(history.search_page(self.archive,'device.jpg')['results'][0]['message'],'question')
        self.assertEqual(history.source_bytes(self.archive,'t',''),zlib.decompress(self.raw_bytes()))
        with self.archive.connection() as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='mail_retained_versions'").fetchone())

    def raw_bytes(self):
        with self.archive.connection() as db:
            return db.execute('SELECT value FROM mail_raw').fetchone()[0]

    def test_new_inbound_open_case_and_extractor_failure(self):
        with patch.object(history,'_extract',wraps=history._extract) as extract:
            history._cache.clear()
            first=history.present('box',self.view,self.summary)
            self.assertEqual(extract.call_count,3)
            new={'id':'latest','body':'The replacement has not arrived.','received_ms':self.now}
            self.view['turns'].append(new)
            self.summary.update(reply_state='pending',latest_customer_message_id='latest')
            self.assertIsNone(history.present('box',self.view,self.summary))
            info=history.present('box',self.view,self.summary,requested=True)
            self.assertEqual(extract.call_count,4)
            self.assertEqual(info['items'][:-1],first['items'])
            self.assertEqual(info['mode'],'with_summary')
            self.assertEqual(info['items'][-1]['message_id'],'latest')
        self.insert()
        with patch.object(history,'excerpts',side_effect=RuntimeError('fixture')):
            doc=history.local_document(self.archive,'t',requested=True)
            self.assertIsNone(doc['history'])
            self.assertEqual(doc['view']['turns'],self.view['turns'])
