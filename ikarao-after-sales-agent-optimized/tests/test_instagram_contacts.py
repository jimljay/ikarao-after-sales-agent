import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import instagram_connection as ig, social_inbox as inbox
from app.instagram_contacts import refresh_contacts, save_profile
from app.operations import OperationsStore


class InstagramContactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = OperationsStore('sqlite', str(Path(tmp.name) / 'store.db'))
        self.addCleanup(self.store.close)
        self.record = dict(channel='instagram', asset_id='100', peer_id='200', direction='inbound',
                           text='sample', timestamp_ms=1000, message_id='fixture')
        inbox.save_message(self.store, self.record)
        self.key = 'social-thread:' + inbox.digest('instagram', '100', '200')

    def test_only_platform_username_is_projected_for_matching_account_and_peer(self):
        old = self.store.get(self.key)
        self.assertIsNone(inbox.public(dict(old, peer_username='200'), inbox.THREAD_FIELDS)['peer_username'])
        for asset, peer, profile_id in [('101','200','200'),('100','200','999'),('100','100','100')]:
            self.assertFalse(save_profile(self.store, asset, peer, {'id':profile_id,'username':'wrong'}))
        self.assertTrue(save_profile(self.store, '100', '200', {'id':'200','name':'Ignored','username':'001234'}))
        new = self.store.get(self.key)
        projected = inbox.public(new, inbox.THREAD_FIELDS)
        self.assertEqual(projected['peer_username'], '001234')
        self.assertTrue(projected['peer_username_verified'])
        self.assertNotIn('peer_name', new)
        self.assertEqual(old, {k:v for k,v in new.items() if k in old})
        self.assertFalse(save_profile(self.store, '100', '200', {'id':'200','name':'Ignored'}))

    def test_profile_fetch_checks_identity_and_reuses_verified_username(self):
        with patch.object(ig,'configuration',return_value=('app','cfg','100','v27.0','url')), \
             patch.object(ig,'active_grant',return_value={'asset':'100','app':'app'}), \
             patch.object(ig,'token_for',return_value='fixture'), patch.object(inbox,'db',return_value=self.store), \
             patch.object(ig,'graph',return_value={'id':'200','username':'visitor'}) as graph:
            refresh_contacts('999',['200'])
            refresh_contacts('100',['100','200'])
            refresh_contacts('100',['200'])
            graph.assert_called_once_with('v27.0','GET','200',{'fields':'id,username'},'fixture')
        self.assertEqual(self.store.get(self.key)['peer_username'], 'visitor')
