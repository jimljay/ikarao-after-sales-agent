"""Read server-produced UTF-8 files through the authenticated download endpoints."""
import json
import re
import time
import unittest
import zlib

import test_api
import test_workbench
from app import mail_export_jobs
from app.mail_archive import CUTOFF_MS, MailArchive
from app.mail_sync import store
from test_mail_export_selection import save_pair


class TextDownloads(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    url = '/review/mailbox/export'
    auth = test_api.HEADERS

    def completed(self, data):
        response = self.client.post(self.url+'-jobs', json=data, headers=self.auth)
        self.assertIn(response.status_code, (200, 202))
        job = response.json()
        for _ in range(200):
            if job['status'] != 'preparing':
                break
            time.sleep(.01)
            job = self.client.get(self.url+'-jobs/'+job['id'], headers=self.auth).json()
        self.assertEqual(job['status'], 'ready', job)
        self.addCleanup(mail_export_jobs.expire, job['id'])
        return job

    def text(self, response, mode):
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers['content-type'], 'text/plain; charset=utf-8')
        self.assertIn('ikarao-'+mode+'.txt',response.headers['content-disposition'])
        self.assertFalse(response.content.startswith(b'PK'))
        return response.content.decode('utf-8')

    def test_body_fields_chronology_grouping_and_single_sided_export(self):
        a = store()
        save_pair(a,'beta',CUTOFF_MS-100)
        save_pair(a,'alpha',CUTOFF_MS)
        long = '第一行 🎤\r\n\r\nSecond line\n' + '长'*35000
        # Storage order may differ from the received millisecond order.
        with a.connection() as db:
            blob = db.execute('SELECT snapshot FROM mail_threads WHERE mailbox=? AND id=?',
                              (a.mailbox,'alpha')).fetchone()[0]
            view = json.loads(zlib.decompress(blob))
            view['turns'][0]['body'] = long
            view['turns'].reverse()
            db.execute('UPDATE mail_threads SET snapshot=? WHERE mailbox=? AND id=?',
                       (zlib.compress(json.dumps(view).encode()),a.mailbox,'alpha'))
        data = dict(format='txt',mode='conversations',selection=dict(kind='explicit',
                    message_ids=['alpha-out','beta-out','alpha-in','alpha-in']))
        job = self.completed(data)
        response = self.client.get(job['download_url'],headers=self.auth)
        body = self.text(response,'conversations')
        self.assertEqual((job['messages'],job['threads'],job['format']), (3,2,'txt'))
        self.assertEqual(body.count('【对话】'),2)
        self.assertIn(long,body)
        self.assertLess(body.index(long),body.index('unique body alpha-out'))
        self.assertNotIn('beta-in',body)
        self.assertIn('日期：2026-12-02 00:00:00（北京时间）',body)
        for phrase in ('主题：matching','方向：已发送','方向：客户来信','发件人：customer@example.test',
                       '收件人：customer@example.test','线程 ID：alpha','消息 ID：alpha-in'):
            self.assertIn(phrase,body)
        data['mode']='messages'
        data['selection']['message_ids']=['beta-in']
        response=self.client.post(self.url,json=data,headers=self.auth)
        single=self.text(response,'messages')
        self.assertIn('unique body beta-in',single)
        self.assertNotIn('unique body beta-out',single)
        self.assertNotIn('【对话】',single)

    def test_cross_page_permissions_snapshot_and_excel_compatibility(self):
        a=store()
        for index in range(55):
            save_pair(a,f't{index:02}',CUTOFF_MS-100-index)
        save_pair(MailArchive(a.path,'other@example.test'),'foreign',CUTOFF_MS)
        token=self.client.get(self.url+'-messages',params={'q':'match'},headers=self.auth).json()['snapshot']
        base=dict(snapshot=token,q='match',selection=dict(kind='all',excluded_message_ids=['t54-in','t00-out']))
        job=self.completed(dict(**base,format='txt'))
        self.assertEqual(self.client.get(job['download_url']).status_code,401)
        with self.assertRaises(Exception) as denied:
            mail_export_jobs.status(job['id'],'another-operator',a.mailbox,download=True)
        self.assertEqual(denied.exception.status_code,404)
        response=self.client.get(job['download_url'],headers=self.auth)
        body=self.text(response,'messages')
        ids=re.findall(r'^消息 ID：(.*)$',body,re.M)
        expected={f't{n:02}-{end}' for n in range(55) for end in ('in','out')}-{'t54-in','t00-out'}
        self.assertEqual(set(ids),expected)
        self.assertEqual((len(ids),job['messages'],int(response.headers['X-Export-Messages'])),(108,108,108))
        self.assertNotIn('foreign',body)
        old=self.completed(base)
        self.assertNotEqual(job['id'],old['id'])
        self.assertEqual(old['format'],'xlsx')
        legacy=self.client.get(old['download_url'],headers=self.auth)
        self.assertTrue(legacy.content.startswith(b'PK'))
        self.assertIn('.xlsx',legacy.headers['content-disposition'])
        save_pair(a,'changed',CUTOFF_MS)
        self.assertEqual(self.client.post(self.url+'-jobs',json=dict(**base,format='txt'),headers=self.auth).status_code,409)
        self.assertEqual(self.client.post(self.url,json={'format':'html'},headers=self.auth).status_code,422)
        self.gmail.send_review_draft.assert_not_called()
