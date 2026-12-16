import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import facebook_contacts as fb, social_inbox as si
from app.operations import OperationsStore
from scripts.backfill_facebook_contacts import run
from tests import test_meta_messaging


def members(*pairs):
    return {'data':[{'id':k,'name':v} for k,v in pairs]}


class FacebookContacts(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path=str(Path(d.name)/'state.db')
        self.store=OperationsStore('sqlite',self.path)
        self.addCleanup(self.store.close)
        env=patch.dict(os.environ,META_PAGE_ID='100',META_GRAPH_VERSION='v27.0')
        env.start();self.addCleanup(env.stop)
        sec=patch.object(fb,'secret',return_value=b'fixture')
        sec.start();self.addCleanup(sec.stop)

    def thread(self,peer,channel='page'):
        r=dict(channel=channel,asset_id='100',peer_id=peer,direction='inbound',text='fixture',
               timestamp_ms=12345,message_id='m'+peer)
        si.save_message(self.store,r)
        return 'social-thread:'+si.digest(si.CHANNELS[channel],'100',peer)

    def test_page_exact_identity_distinct_names_and_backfill_idempotence(self):
        key=self.thread('200')
        self.thread('201')
        ig=self.thread('200','instagram')
        before=self.store.get(key)
        rows=[{'participants':members(('100','Brand'),(p,'Alex'))} for p in ('200','201')]
        with patch.object(fb,'graph',return_value={'data':rows}) as graph:
            self.assertEqual(run(self.path,'100')['participants'],2)
            self.assertEqual(run(self.path,'100',apply=True)['saved'],2)
            self.assertEqual(run(self.path,'100',apply=True)['pending_before'],0)
            self.assertEqual(graph.call_count,2)
        for peer in ('200','201'):
            row=self.store.get('social-thread:'+si.digest('facebook','100',peer))
            result=si.public(row,si.THREAD_FIELDS)
            self.assertEqual((result['peer_id'],result['peer_name'],result['peer_name_verified']),(peer,'Alex',True))
        self.assertNotIn('peer_name',self.store.get(ig))
        self.assertEqual(before,{k:self.store.get(key)[k] for k in before})

    def test_ambiguous_and_unusable_participants_and_bound_message_evidence(self):
        peers={'200','201','202','203','204','205','206'}
        source=lambda p,v:{'from':{'id':'100','name':'Brand'},'to':members((p,v))}
        rows=[{'participants':members(('100','Brand'),('200',v))} for v in ('Alice','Beth')]
        rows.extend([{'participants':members(('100','Brand'),('201','Facebook User'),('202','Brand'),
                                              ('203','123-456'),('204','音 楽'))},
                     {'participants':members(('999','Brand'),('205','Wrong page'))},
                     {'messages':{'data':[source('201','Historical person'),source('206','A. B.')]}}])
        with patch.object(fb,'graph',return_value={'data':rows}):
            good,bad=fb.lookup('100',peers)
        self.assertEqual(good,{'204':('音 楽','participants'),'206':('A. B.','message_participant')})
        self.assertEqual(bad['200'],'conflicting_names')
        self.assertEqual(bad['201'],'name_unavailable')
        self.assertEqual(bad['205'],'no_exact_peer')
        self.assertTrue(all(not fb.valid_name(v) for v in ('123456','１２３','Ikarao','...')))

    def test_targeted_receipt_refresh_dedup_and_ordering(self):
        key=self.thread('200')
        with patch.object(si,'db',return_value=self.store), patch.object(fb,'graph',return_value={
                'data':[{'participants':members(('100','Brand'),('200','Peer'))}]}) as graph:
            fb.refresh_contacts('101',{'200'})
            fb.refresh_contacts('100',{'200'})
            fb.refresh_contacts('100',{'200'})
            self.assertEqual(graph.call_count,1)
            self.assertEqual(graph.call_args.args[3]['user_id'],'200')
        self.assertFalse(fb.save_name(self.store,'100','200','Old','participants',1))
        self.assertEqual(self.store.get(key)['peer_name'],'Peer')

    def test_bound_message_requires_exact_page_peer_and_message(self):
        def message(mid='m', sender='100',recipient='200'):
            return {'id':mid,'from':{'id':sender,'name':'BRAND'},'to':members((recipient,'Original Name'))}
        for record in [message('other'),message(sender='101'),message(recipient='201')]:
            with patch.object(fb,'graph',return_value=record):
                self.assertIsNone(fb.message_name('100','200','m'))
        with patch.object(fb,'graph',return_value=message()):
            self.assertEqual(fb.message_name('100','200','m'),'Original Name')

    def test_verified_webhook_schedules_page_enrichment_for_inbound_only(self):
        fx=test_meta_messaging.MetaConnection();fx.setUp();self.addCleanup(fx.doCleanups)
        with patch.object(fb,'refresh_contacts') as refresh:
            self.assertEqual(fx.deliver().status_code,200)
            refresh.assert_called_once_with('page1',{'visitor'})
            self.assertEqual(fx.deliver(echo=True).status_code,200)
            self.assertEqual(fx.deliver(signature=False).status_code,403)
            self.assertEqual(refresh.call_count,1)
