"""Message-level history selection through the same endpoints used by the workbench."""
import io
import time
import unittest

from openpyxl import load_workbook

import test_api
import test_workbench
from app import mail_disposition, mail_export_jobs
from app.mail_archive import CUTOFF_MS, MailArchive
from app.mail_sync import store


def save_pair(archive, tid, ms, subject='matching'):
    customer = 'customer@example.test'
    turns, originals = [], []
    for suffix, outgoing in (('in', False), ('out', True)):
        sender, to = (archive.mailbox, customer) if outgoing else (customer, archive.mailbox)
        mid = tid + '-' + suffix
        headers = {'From': sender, 'To': to, 'Subject': subject, 'Message-ID': f'<{mid}>'}
        if outgoing:
            headers['In-Reply-To'] = f'<{tid}-in>'
        turns.append(dict(id=mid, sender=sender, body='unique body ' + mid, subject=subject,
                          received_ms=ms + int(outgoing), is_support=outgoing))
        originals.append(dict(id=mid, labelIds=['SENT' if outgoing else 'INBOX'],
                              payload={'headers': [dict(name=k, value=v) for k, v in headers.items()]}))
    archive.save(dict(thread_id=tid, subject=subject, turns=turns), dict(subject=subject, reply_state='replied'),
                 [], dict(id=tid, messages=originals))


class MessageSelectionAPI(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown
    root = '/review/mailbox/export'
    auth = test_api.HEADERS

    def rows(self, response):
        self.assertEqual(response.status_code, 200)
        with io.BytesIO(response.content) as content:
            book = load_workbook(content, read_only=True)
            try:
                rows = list(book['邮件1'].values)[1:]
            finally:
                book.close()
        self.assertEqual(int(response.headers['X-Export-Messages']), len(rows))
        self.assertEqual(int(response.headers['X-Export-Threads']), len({r[8] for r in rows}))
        return rows

    def job(self, response):
        self.assertIn(response.status_code, (200, 202), response.text)
        job = response.json()
        for _ in range(150):
            if job['status'] != 'preparing':
                break
            time.sleep(.01)
            job = self.client.get(self.root+'-jobs/'+job['id'], headers=self.auth).json()
        self.assertEqual(job['status'], 'ready', job)
        self.addCleanup(mail_export_jobs.expire, job['id'])
        return job

    def test_pages_select_all_exclusions_and_one_sided_selection_in_both_modes(self):
        archive = store()
        for index in range(56):
            save_pair(archive, f't{index:02}', CUTOFF_MS-200+index)
        save_pair(archive, 'unmatched', CUTOFF_MS+1, subject='out of scope')
        save_pair(MailArchive(archive.path, 'other@example.test'), 'foreign', CUTOFF_MS+1)
        base = dict(state='all', q='matching', scope='archive')
        first = self.client.get(self.root+'-messages', params=base, headers=self.auth).json()
        second = self.client.get(self.root+'-messages', params=dict(**base, offset=first['next_offset'],
                                snapshot=first['snapshot']), headers=self.auth).json()
        self.assertEqual(len(first['messages']), 100)
        self.assertEqual(len(second['messages']), 12)
        self.assertIsNone(second['next_offset'])
        self.assertNotIn('body', second['messages'][0])
        all_ids = {r['message_id'] for r in first['messages'] + second['messages']}
        self.assertEqual(len(all_ids), 112)
        chosen = {'t00-in', 't55-out'}
        selection = dict(kind='explicit', message_ids=['t00-in','t00-in','t55-out','unmatched-in','foreign-out'])
        for mode in ('conversations', 'messages'):
            data = dict(**base, mode=mode, snapshot=first['snapshot'], selection=selection)
            preflight = self.job(self.client.post(self.root+'-count', json=data, headers=self.auth))
            job = self.job(self.client.post(self.root+'-jobs', json=data, headers=self.auth))
            response = self.client.get(job['download_url'], headers=self.auth)
            rows = self.rows(response)
            self.assertEqual([preflight['messages'], job['messages'], preflight['threads'], job['threads']], [2]*4)
            self.assertEqual({r[9] for r in rows}, chosen)
            self.assertEqual({r[7] for r in rows}, {'unique body '+mid for mid in chosen})
            self.assertTrue(all(r[10] is None for r in rows))
            data['selection'] = dict(kind='all', excluded_message_ids=['t55-in', 't55-in', 'foreign-out'])
            preflight = self.job(self.client.post(self.root+'-count', json=data, headers=self.auth))
            rows = self.rows(self.client.post(self.root, json=data, headers=self.auth))
            self.assertEqual((preflight['threads'], preflight['messages']), (56,111))
            self.assertEqual({r[9] for r in rows}, all_ids-{'t55-in'})
            self.assertIsNone(next(r[10] for r in rows if r[9]=='t55-out'))
            self.assertEqual(next(r[10] for r in rows if r[9]=='t00-out'), 't00-in')
        self.gmail.send_review_draft.assert_not_called()

    def test_snapshot_and_permission_boundaries_and_explicit_empty(self):
        archive = store()
        save_pair(archive, 'one', CUTOFF_MS+1)
        page = self.root+'-messages'
        self.assertEqual(self.client.get(page).status_code, 401)
        token = self.client.get(page, headers=self.auth).json()['snapshot']
        empty = dict(kind='explicit', message_ids=[])
        for route in (self.root, self.root+'-count', self.root+'-jobs'):
            self.assertEqual(self.client.post(route, json={'selection':empty}).status_code, 401)
            for invalid in [dict(kind='all', message_ids=[]), dict(kind='explicit'),
                            dict(kind='explicit', message_ids=['x'*129])]:
                self.assertEqual(self.client.post(route, json={'selection':invalid}, headers=self.auth).status_code, 422)
        rows = self.rows(self.client.post(self.root, json={'selection':empty, 'snapshot':token}, headers=self.auth))
        self.assertEqual(rows, [])
        save_pair(archive, 'two', CUTOFF_MS+2)
        for route in (self.root, self.root+'-count', self.root+'-jobs'):
            self.assertEqual(self.client.post(route,json={'snapshot':token},headers=self.auth).status_code,409)
        self.assertEqual(self.client.get(page, params={'snapshot':token,'offset':1},headers=self.auth).status_code,409)

    def test_marked_filter_remains_message_scoped_when_grouping(self):
        archive = store()
        # Archive shows an older human decision that predates the actual send.
        mail_disposition.set_status(archive, dict(thread_id='paired', turns=[
            {'id':'paired-in', 'sender':'customer@example.test'}]), 'paired-in', True,
            {'id':'staff','name':'Staff'},0)
        save_pair(archive, 'paired', CUTOFF_MS)
        for mode in ('messages','conversations'):
            args = dict(state='no_reply', mode=mode)
            page = self.client.get(self.root+'-messages', params=args, headers=self.auth).json()
            self.assertEqual([m['message_id'] for m in page['messages']], ['paired-in'])
            for selection in (dict(kind='explicit',message_ids=['paired-out']),
                              dict(kind='all',excluded_message_ids=['paired-in'])):
                request = dict(**args, selection=selection)
                counted = self.job(self.client.post(self.root+'-count', json=request, headers=self.auth))
                rows = self.rows(self.client.post(self.root, json=request, headers=self.auth))
                self.assertEqual((counted['messages'], rows), (0, []))

    def test_distinct_selection_job_identity_and_cold_marked_messages(self):
        archive = store()
        for mid in ['m1','m2']:
            mail_disposition.set_status(archive, dict(thread_id='old', turns=[{'id':mid,'sender':'a@example.test'}]),
                                        mid, True, {'id':'staff','name':'Staff'},0)
        base = dict(state='no_reply')
        page = self.client.get(self.root+'-messages', params=base, headers=self.auth).json()
        self.assertEqual([r['message_id'] for r in page['messages']], ['m1','m2'])
        def submit(ids):
            payload = dict(**base, selection=dict(kind='explicit',message_ids=ids))
            return self.job(self.client.post(self.root+'-jobs', json=payload, headers=self.auth))
        first = submit(['m1'])
        self.assertEqual(submit(['m1','m1'])['id'], first['id'])
        second = submit(['m2'])
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual([r[9] for r in self.rows(self.client.get(second['download_url'],headers=self.auth))], ['m2'])
