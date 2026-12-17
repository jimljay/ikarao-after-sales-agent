import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import facebook_inbound_sync as sync, meta_messaging as hooks, social_inbox as inbox
from app.operations import OperationsStore


class FacebookRecovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = OperationsStore('sqlite', str(Path(self.temp.name)/'ops.db'))
        self.addCleanup(self.store.close)
        self.page, self.peer = '123', '234'
        self.thread = inbox.digest('facebook', self.page, self.peer)
        self.iso = '2026-12-17T01:15:42+00:00'
        self.stamp = sync.timestamp(self.iso)
        self.record = dict(channel='page', asset_id=self.page, peer_id=self.peer, timestamp_ms=self.stamp,
                           direction='inbound', message_id='first', text='fixture')

    def graph(self, path, params):
        if path.endswith('/conversations'):
            rows = [{'id':'c','updated_time':self.iso}]
            if params['folder']=='inbox' and 'after' not in params:
                return {'data':[], 'paging':{'next':'https://unrelated.invalid/?after=more'}}
        else:
            rows = [dict(id='first', created_time=self.iso, message='fixture',
                         **{'from':{'id':self.peer,'name':'Fixture'}, 'to':{'data':[{'id':self.page}]}}),
                    dict(id='other', created_time=self.iso,
                         **{'from':{'id':'foreign'}, 'to':{'data':[{'id':'not-the-page'}]}})]
        return {'data':rows}

    def test_duplicate_folders_cursor_retry_and_delayed_webhook(self):
        def scan():
            return sync.collect(self.store,self.page,self.stamp-1,self.stamp,self.graph)
        self.assertEqual(scan()['inbound_new'],1)
        self.assertEqual(scan()['matched'],1)
        thread=self.store.get('social-thread:'+self.thread)
        self.assertEqual((thread['status'],thread['peer_name']),('pending','Fixture'))
        evidence='social-evidence:'+inbox.digest('facebook',self.page)
        self.assertIsNone(self.store.get(evidence))
        inbox.save_message(self.store,dict(self.record,delivery='standby'))
        self.assertTrue(self.store.get('social-thread:'+self.thread)['standby_only'])
        scan()
        self.assertTrue(self.store.get('social-thread:'+self.thread)['standby_only'])
        inbox.save_message(self.store,dict(self.record,delivery='primary'))
        self.assertFalse(self.store.get('social-thread:'+self.thread)['standby_only'])
        self.assertEqual(self.store.get(evidence)['last_inbound_ms'],self.stamp)
        self.assertEqual(len(inbox.query_rows(self.store,['social-messages:'+self.thread],'history',20,0)),1)

    def test_paging_failure_leaves_checkpoint_and_releases_lease(self):
        env={'META_PAGE_ID':self.page,'META_GRAPH_VERSION':'v27.0','META_APP_ID':'999'}
        key='facebook-conversations-sync:'+self.page
        self.store._atomic(key,lambda _:({'checkpoint':123,'kind':'facebook-sync'},None))
        with patch.dict(os.environ,env),patch.object(inbox,'db',return_value=self.store),patch.object(sync,'secret',return_value=b'x'),patch.object(sync,'pages',side_effect=ValueError):
            with self.assertRaises(ValueError):
                sync.run_once()
            state=self.store.get(key)
            self.assertEqual(state['checkpoint'],123)
            self.assertGreater(state['retry_at'],0)
            self.assertIsNone(sync.run_once())
        self.assertEqual(self.store.get('lease:'+key)['owner'],'')

    def test_bounded_head_keeps_the_full_checkpoint_and_recovers_overflow(self):
        key = 'facebook-conversations-sync:'+self.page
        now = self.stamp//1000
        env = dict(META_PAGE_ID=self.page, META_APP_ID='999', META_GRAPH_VERSION='v27.0')
        row = self.graph('c/messages', {})['data'][0]
        def respond(path, params):
            if path.endswith('subscribed_apps'):
                return {'data':[{'id':'999'}]}
            if 'messages.limit' in params.get('fields',''):
                return {'data':[{'id':'c','messages':{'data':[row]}}]}
            if path.endswith('/messages'):
                return {'data':[row,dict(row,id='overflow')]}
            return self.graph(path, params)
        self.store._atomic(key, lambda _:({'checkpoint':now-90,'completed_at':now-20},None))
        with patch.dict(os.environ,env), patch.object(inbox,'db',return_value=self.store), patch.object(sync,'secret',return_value=b'x'), patch.object(sync.httpx,'Client') as client, patch.object(sync.time,'time',return_value=now) as clock:
            client.return_value.__enter__.return_value.get.side_effect = lambda path,params: self._response(respond(path,params))
            self.assertEqual(sync.run_once()['inbound_new'],1)
            self.assertEqual(self.store.get(key)['checkpoint'],now-90)
            self.assertIsNone(sync.run_once())
            clock.return_value+=16
            self.assertEqual(sync.run_once()['matched'],1)
            self.assertEqual(self.store.get(key)['checkpoint'],now-90)
            clock.return_value+=120
            counts=sync.run_once()
            self.assertEqual((counts['inbound_new'],counts['matched']),(1,1))
            self.assertEqual(self.store.get(key)['checkpoint'],clock.return_value)

    def test_head_rate_limit_defers_both_scans_without_advancing_checkpoint(self):
        key='facebook-conversations-sync:'+self.page
        now=self.stamp//1000
        self.store._atomic(key,lambda _:({'checkpoint':now-90,'completed_at':now-20},None))
        env=dict(META_PAGE_ID=self.page,META_APP_ID='999',META_GRAPH_VERSION='v27.0')
        import httpx
        response=httpx.Response(429,headers={'Retry-After':'300'},request=httpx.Request('GET','https://fixture.test'))
        with patch.dict(os.environ,env), patch.object(inbox,'db',return_value=self.store), patch.object(sync,'secret',return_value=b'x'), patch.object(sync.httpx,'Client') as client, patch.object(sync.time,'time',return_value=now) as clock:
            client.return_value.__enter__.return_value.get.return_value=response
            with self.assertRaises(httpx.HTTPStatusError):
                sync.run_once()
            clock.return_value+=150
            self.assertIsNone(sync.run_once())
            self.assertEqual(self.store.get(key)['checkpoint'],now-90)
            self.assertEqual(self.store.get(key)['retry_at'],now+300)

    @staticmethod
    def _response(data):
        from unittest.mock import Mock
        response = Mock()
        response.json.return_value=data
        return response

    def test_page_mixed_batches_validate_asset_and_preserve_primary(self):
        def event(mid, recipient):
            return dict(sender={'id':self.peer},recipient={'id':recipient},timestamp=self.stamp,message={'mid':mid})
        good=event('first',self.page)
        with patch.dict(os.environ,META_PAGE_ID=self.page):
            refs=list(hooks.message_refs({'object':'page','entry':[dict(id=self.page,messaging=[good],
                standby=[good,event('second',self.page),event('foreign','other')])]}))
        self.assertEqual([(r['message_id'],r['delivery']) for r in refs],
                         [('first','primary'),('first','standby'),('second','standby')])
        for record in refs:inbox.save_message(self.store,record)
        self.assertEqual(self.store.get('social-message:'+inbox.digest(self.thread,'first'))['delivery'],'primary')
