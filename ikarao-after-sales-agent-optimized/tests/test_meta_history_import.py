import tempfile
import unittest
from collections import Counter
from pathlib import Path

import httpx
from app.operations import OperationsStore
from app.social_inbox import digest, save_message
from scripts.import_meta_history import HistoricalRecords, GraphFailure, collect, pages


class HistoryImport(unittest.TestCase):
    def test_two_channels_pagination_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OperationsStore('sqlite', str(Path(tmp) / 'test.db'))
            self.addCleanup(store.close)
            for channel, owner, peer in [('facebook','123','visitor'), ('instagram','789','visitor')]:
                time = '2026-12-14T10:00:00+00:00'
                def msg(mid, sender, recipient):
                    return {'id':mid,'from':{'id':sender},'to':{'data':[{'id':recipient}]},
                            'created_time':time,'message':'sample'}
                def http(request):
                    self.assertEqual(request.method,'GET')
                    self.assertNotIn('access_token',request.url.params)
                    if request.url.params.get('after')=='more':
                        return httpx.Response(200,json={'data':[msg('m2',owner,peer)]})
                    return httpx.Response(200,json={'data':[{'id':'conv','messages':{
                        'data':[msg('m1',peer,owner),msg('other','foreign','foreign2')],
                        'paging':{'next':'https://graph.facebook.com/v27.0/conv/messages?after=more&access_token=fixture'}}}]})
                # A newer signed inbound arrives before the history run.
                obj='page' if channel=='facebook' else 'instagram'
                save_message(store,dict(channel=obj,asset_id=owner,peer_id=peer,message_id='recent',
                                        direction='inbound',text='current',timestamp_ms=1800000000000))
                evidence_key='social-evidence:'+digest(channel,owner)
                evidence=store.get(evidence_key)
                for _ in range(2):
                    counts=Counter()
                    with httpx.Client(base_url='https://graph.facebook.com/v27.0/',transport=httpx.MockTransport(http)) as client:
                        collect(client,channel,'123','123',owner,HistoricalRecords(store),counts,1800000000000)
                    self.assertEqual(counts['processed'],2)
                    self.assertEqual(counts['unresolved_identity_or_time'],1)
                thread_id=digest(channel,owner,peer)
                self.assertEqual(store.get('social-thread:'+thread_id)['last_message'],'current')
                self.assertEqual(store.get(evidence_key),evidence)
                self.assertEqual(store._conn.execute('select count(*) from operations where kind=?',
                                                     ('social-messages:'+thread_id,)).fetchone()[0],3)

    def test_facebook_history_without_delivery_preserves_standby_only(self):
        store = OperationsStore('sqlite', ':memory:')
        self.addCleanup(store.close)
        tid = digest('facebook', '123', 'visitor')
        key = 'social-thread:' + tid
        save_message(store, dict(channel='page', asset_id='123', peer_id='visitor', direction='inbound',
                                 message_id='live', timestamp_ms=1_790_000_000_000, delivery='standby'))
        self.assertIs(store.get(key)['standby_only'], True)

        # Newer than the standby event, but still before the import cutoff.
        message = {'id': 'history', 'from': {'id': 'visitor'}, 'to': {'data': [{'id': '123'}]},
                   'created_time': '2026-12-14T10:00:00+00:00', 'message': 'historical question'}
        def http(request):
            return httpx.Response(200, json={'data': [{'id': 'conv', 'messages': {'data': [message]}}]})

        counts = Counter()
        with httpx.Client(base_url='https://graph.facebook.com/v27.0/', transport=httpx.MockTransport(http)) as client:
            collect(client, 'facebook', '123', '123', '123', HistoricalRecords(store), counts, 1_800_000_000_000)
        self.assertEqual(counts['processed'], 1)
        imported = store.get('social-message:' + digest(tid, 'history'))
        self.assertEqual(imported['direction'], 'inbound')
        self.assertIsNone(imported.get('delivery'))
        thread = store.get(key)
        self.assertEqual(thread['last_mid'], 'history')
        self.assertIs(thread['standby_only'], True)

    def test_history_write_boundaries(self):
        store = OperationsStore('sqlite', ':memory:')
        self.addCleanup(store.close)
        history = HistoricalRecords(store)
        evidence = 'social-evidence:asset'
        display = 'ig-outbound-display:thread'
        message = 'social-message:mid'
        self.assertIsNone(history._atomic_multi([evidence], lambda _: self.fail('evidence update ran')))
        with self.assertRaisesRegex(ValueError, 'Unexpected read category'):
            history.get(evidence)
        with self.assertRaisesRegex(ValueError, 'Unexpected write category'):
            history._atomic_multi([message, evidence], lambda _: (None, None))
        for key in (evidence, display, 'social-preview:intent'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'Unexpected write category'):
                history._atomic_multi([message, display], lambda _: ({message: {}, key: {}}, None))
            self.assertIsNone(store.get(key))
            self.assertIsNone(store.get(message))

    def test_instagram_history_reads_pairs_and_redacts_linked_receipt(self):
        store = OperationsStore('sqlite', ':memory:')
        self.addCleanup(store.close)
        history = HistoricalRecords(store)
        thread = digest('instagram', 'brand', 'visitor')
        display = 'ig-outbound-display:' + thread
        receipt = 'social-message:' + digest(thread, 'r')
        pairs = {'pairs': {'echo': {'e': ['r']}, 'receipt': {'r': ['e']}}}
        store._atomic(display, lambda _: (pairs, None))
        outbound = dict(channel='instagram', asset_id='brand', peer_id='visitor', direction='outbound')
        save_message(history, dict(outbound, message_id='r', text='sample', timestamp_ms=1000))
        self.assertEqual(history.get(receipt)['text'], 'sample')
        save_message(history, dict(outbound, message_id='e', withdrawn=True))
        # Index the linked receipt without preloading it in the transaction.
        linked = history._atomic_multi([display], lambda rows: ({display: None}, rows[receipt]))
        self.assertTrue(linked['withdrawn'])
        self.assertEqual(history.get(display), pairs)

    def test_pagination_never_follows_foreign_host(self):
        with self.assertRaises(GraphFailure):
            list(pages(None, {'data':[],'paging':{'next':'https://other.invalid/'}}))
