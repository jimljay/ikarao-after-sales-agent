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
