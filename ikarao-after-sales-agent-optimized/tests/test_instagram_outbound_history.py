import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import instagram_outbound_history as hist, social_inbox as si, instagram_connection as ig
from app.operations import OperationsStore


class OutboundHistory(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=OperationsStore('sqlite',str(Path(tmp.name)/'store.db'))
        self.addCleanup(self.store.close)
        self.tid=si.digest('instagram','brand','visitor')

    def add(self,mid,*,echo=False,sent=False,stamp=60001,text='same',direction='outbound'):
        row=dict(channel='instagram',asset_id='brand',peer_id='visitor',direction=direction,
                 message_id=mid,text=text,timestamp_ms=stamp)
        if echo:
            row['delivery']='primary'
        si.save_message(self.store,row)
        if sent:
            self.store._atomic('intent-'+mid,lambda _:(dict(kind='social-preview',state='sent',
                mid=mid,thread_id=self.tid),None))

    def check(self,official):
        thread=self.store.get('social-thread:'+self.tid)
        rows=si.query_rows(self.store,['social-messages:'+self.tid],'history',201,0)
        plans=hist.candidates(rows,1_000_000)
        with patch.object(hist,'authoritatives',return_value=official):
            return hist.reconcile(self.store,thread,plans,force=True)

    def ids(self,limit=100,offset=0):
        thread=self.store.get('social-thread:'+self.tid)
        return [r['id'] for r in hist.display_page(self.store,thread,limit,offset,None)]

    def message_key(self,mid):
        return 'social-message:'+si.digest(self.tid,mid)

    def pair(self):
        self.add('e',echo=True)
        self.add('r',sent=True,stamp=60002)
        self.assertTrue(self.check({'1':{'r'}}))

    def withdraw_echo(self):
        si.save_message(self.store,dict(channel='instagram',asset_id='brand',peer_id='visitor',
            direction='outbound',message_id='e',withdrawn=True))

    def assert_pair_redacted(self):
        for mid in ('e','r'):
            row=self.store.get(self.message_key(mid))
            self.assertIs(row['withdrawn'],True)
            self.assertEqual(row['text'],'[消息已撤回]')
        thread=self.store.get('social-thread:'+self.tid)
        self.assertEqual(thread['last_mid'],'r')
        self.assertEqual(thread['last_message'],'[消息已撤回]')

    def test_reconcile_persists_bidirectional_pairs(self):
        self.pair()
        display=self.store.get('ig-outbound-display:'+self.tid)
        self.assertEqual(display['pairs'],{'echo':{'e':['r']},'receipt':{'r':['e']}})

    def test_echo_withdrawal_commits_both_rows_and_latest_preview_atomically(self):
        self.pair()
        # Fail the preview write and verify neither message was committed separately.
        conn=self.store._conn
        conn.execute("""CREATE TEMP TRIGGER fail_preview BEFORE INSERT ON operations
            WHEN NEW.key LIKE 'social-thread:%' BEGIN SELECT RAISE(ABORT,'preview failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'preview failed'):
            self.withdraw_echo()
        conn.execute('DROP TRIGGER fail_preview')
        for mid in ('e','r'):
            self.assertEqual(self.store.get(self.message_key(mid))['text'],'same')
        self.assertEqual(self.store.get('social-thread:'+self.tid)['last_message'],'same')
        self.withdraw_echo()
        self.assert_pair_redacted()

    def test_display_redacts_stale_receipt_when_echo_is_withdrawn(self):
        self.pair()
        key=self.message_key('r')
        stale=self.store.get(key)
        self.withdraw_echo()
        self.store._atomic(key,lambda _:(stale,None))
        self.assertEqual(self.store.get(key)['text'],'same')
        thread=self.store.get('social-thread:'+self.tid)
        page=hist.display_page(self.store,thread,100,0,None)
        self.assertIn('r',[row['id'] for row in page])
        for row in page:
            self.assertIs(row['withdrawn'],True)
            self.assertEqual(row['text'],'[消息已撤回]')

    def test_echo_withdrawn_during_platform_check_before_pair_commit(self):
        self.add('e',echo=True)
        self.add('r',sent=True,stamp=60002)
        thread=self.store.get('social-thread:'+self.tid)
        rows=si.query_rows(self.store,['social-messages:'+self.tid],'history',201,0)
        plans=hist.candidates(rows,1_000_000)
        def verify(_):
            self.withdraw_echo()
            return {'1':{'r'}}
        with patch.object(hist,'authoritatives',side_effect=verify):
            self.assertTrue(hist.reconcile(self.store,thread,plans,force=True))
        self.assert_pair_redacted()

    def test_late_receipt_checks_already_withdrawn_echo(self):
        self.add('e',echo=True)
        self.withdraw_echo()
        pairs={'echo':{'e':['r']},'receipt':{'r':['e']}}
        self.store._atomic('ig-outbound-display:'+self.tid,
            lambda _:(dict(kind='ig-outbound-display',pairs=pairs),None))
        self.add('r',sent=True,stamp=60002)
        self.assert_pair_redacted()

    def test_one_real_send_plus_echo_only_hidden_after_set_and_confirmed_receipt_agree(self):
        self.add('r',sent=True);self.add('e',echo=True)
        self.assertEqual(len(self.ids()),2)
        self.assertTrue(self.check({'1':{'r'}}))
        self.assertEqual(self.ids(),['r'])
        self.assertIsNotNone(self.store.get('social-message:'+si.digest(self.tid,'e')))
        self.add('additional',echo=True)
        self.assertEqual(set(self.ids()),{'e','r','additional'})

    def test_two_identical_real_sends_retain_both_with_pagination_and_inbound(self):
        self.add('r1',sent=True);self.add('r2',sent=True);self.add('e1',echo=True);self.add('e2',echo=True)
        self.add('incoming',direction='inbound')
        self.assertTrue(self.check({'1':{'r1','r2'}}))
        ids=self.ids()
        self.assertEqual(set(ids),{'r1','r2','incoming'})
        self.assertEqual(sum((self.ids(1,i) for i in range(3)),[]),ids)
        self.assertEqual(self.ids(1,3),[])

    def test_verified_old_window_survives_more_than_200_later_messages(self):
        self.add('r',sent=True);self.add('e',echo=True)
        self.assertTrue(self.check({'1':{'r'}}))
        for i in range(240):
            self.add('in'+str(i),direction='inbound',stamp=130000+i)
        self.assertEqual(self.ids(1,240),['r'])
        self.assertEqual(self.ids(1,241),[])

    def test_third_platform_send_or_missing_receipt_cannot_hide_echo(self):
        self.add('r',sent=True);self.add('e',echo=True)
        for official in [{'1':{'r','native'}},{'1':{'native'}},{}]:
            self.assertFalse(self.check(official))
            self.assertEqual(len(self.ids()),2)
        self.store._atomic('intent-r',lambda _:({'kind':'social-preview','state':'ready','thread_id':self.tid},None))
        self.assertFalse(self.check({'1':{'r'}}))
        self.assertEqual(len(self.ids()),2)

    def test_canonical_echo_even_in_another_minute_preserves_real_same_text_sends(self):
        self.add('receipt',sent=True);self.add('native',echo=True)
        self.assertFalse(self.check({'1':{'receipt'},'2':{'native'}}))
        self.assertEqual(set(self.ids()),{'receipt','native'})
        # Even an unrelated opaque echo ID cannot stand in for a second delivery whose
        # official ID is missing locally.
        self.assertFalse(self.check({'1':{'receipt'},'2':{'other-platform-id'}}))
        self.assertEqual(set(self.ids()),{'receipt','native'})

    def test_platform_reader_checks_full_pagination_asset_peer_and_every_message_direction(self):
        pair={'data':[{'id':'brand'},{'id':'visitor'}]}
        msg=lambda mid:dict(id=mid,created_time='1970-01-01T00:01:01+00:00',
                            **{'from':{'id':'brand'},'to':{'data':[{'id':'visitor'}]}})
        first={'data':[{'id':'other','participants':{'data':[{'id':'other'},{'id':'visitor'}]}}],
               'paging':{'next':'not-followed','cursors':{'after':'second'}}}
        second={'data':[{'id':'conv','participants':pair}]}
        conv={'id':'conv','participants':pair,'messages':{'data':[msg('one')],
              'paging':{'next':'not-followed','cursors':{'after':'more'}}}}
        for last,valid in [({'data':[msg('two')]},True),({'data':[{'id':'two'}]},False)]:
            with patch.object(ig,'configuration',return_value=('app','cfg','brand','v27.0','url')), \
                 patch.object(ig,'active_grant',return_value={'asset':'brand','app':'app'}), \
                 patch.object(ig,'token_for',return_value='test'), \
                 patch.object(ig,'graph',side_effect=[first,second,conv,last]) as graph:
                if valid:
                    self.assertEqual(hist.authoritatives({'peer_id':'visitor','asset_id':'brand'}),{'1':{'one','two'}})
                else:
                    with self.assertRaises((KeyError,ValueError)):
                        hist.authoritatives({'peer_id':'visitor','asset_id':'brand'})
                self.assertTrue(all(c.args[1]=='GET' for c in graph.call_args_list))
