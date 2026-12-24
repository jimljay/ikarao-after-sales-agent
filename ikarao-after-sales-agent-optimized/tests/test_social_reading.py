import asyncio
import hmac
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app import instagram_outbound_history, social_history_sync as history
from app import social_inbox as inbox, social_reading as reading
from app.meta_messaging import ENDPOINT
from app.operations import OperationsStore
import test_meta_messaging


def add(store, channel='instagram', mid='message', **values):
    asset = 'ig1' if channel == 'instagram' else 'page1'
    row = dict(channel='instagram' if channel == 'instagram' else 'page', asset_id=asset,
               peer_id='visitor', message_id=mid, direction='inbound', text='Where is my order?',
               timestamp_ms=1_000_000)
    inbox.save_message(store, {**row, **values})
    return inbox.digest(channel, asset, 'visitor')


def allow(store, channel, asset, **overrides):
    permission = dict(kind='social-reading-source', status='verified', epoch='test-epoch',
                      valid_until=time.time()+200)
    permission.update(overrides)
    store._atomic(reading.reading_key(channel, asset), lambda _: (permission, None))
    return permission


def make_graph(channel='instagram', **values):
    return {'id':'a', 'created_time':'2026-12-23T05:00:00+00:00',
            'from':{'id':'visitor'}, 'to':{'data':[{'id':'ig1' if channel=='instagram' else 'page1'}]},
            'message':'Where is my tracking number?', **values}


class SocialReadingTest(unittest.TestCase):
    def setUp(self):
        self.workbench = test_meta_messaging.MetaConnection()
        self.addCleanup(self.workbench.doCleanups)
        self.workbench.setUp()

    def test_facebook_reads_only_saved_state(self):
        self.open_reopen_and_list_use_saved_state_only('facebook', 'page1')

    def test_instagram_reads_only_saved_state(self):
        self.open_reopen_and_list_use_saved_state_only('instagram', 'ig1')

    def open_reopen_and_list_use_saved_state_only(self, channel, asset):
        workbench = self.workbench
        store = workbench.db
        tid = add(store, channel)
        if channel == 'instagram':
            add(store, channel, 'receipt', direction='outbound', text='Matching local receipt')
            add(store, channel, 'echo', direction='outbound', text='Matching local receipt', delivery='primary')
            rows = inbox.query_rows(store, ['social-messages:' + tid], 'history', 10, 0)
            assert instagram_outbound_history.candidates(rows,time.time()*1000)
        url = '/review/social/threads/' + tid
        allow(store, channel, asset)
        assert workbench.client.get(url).json()['reading'] == {'status': 'pending'}
        asyncio.run(reading.prepare(store, channel, asset, None))
        original = store.get('social-thread:' + tid)
        with patch.object(instagram_outbound_history, 'reconcile', side_effect=AssertionError), \
             patch('app.instagram_connection.graph', side_effect=AssertionError), \
             patch('app.llm_providers.build_llm_provider', side_effect=AssertionError), \
             patch.object(store, '_atomic_multi', side_effect=AssertionError):
            for _ in range(2):
                response = workbench.client.get(url)
                assert response.status_code == 200
                assert response.json()['reading']['intent_label'] == '咨询订单'
            assert workbench.client.get('/review/social/threads?view=history').json()['items'][0]['intent_label'] == '咨询订单'
        assert store.get('social-thread:' + tid) == original
        allow(store, channel, asset, status='denied', valid_until=0)
        assert workbench.client.get(url).json()['reading'] == {'status': 'blocked'}
        assert workbench.client.get('/review/social/threads?view=history').json()['items'][0]['intent_label'] == ''
        allow(store, channel, asset, epoch='replacement-grant')
        assert workbench.client.get(url).json()['reading'] == {'status': 'pending'}
        with patch.dict(os.environ, {inbox.ASSETS['page' if channel=='facebook' else 'instagram']: 'other'}):
            assert workbench.client.get(url).status_code == 404

    def test_edits_withdrawal_replays_and_fencing(self):
        workbench = self.workbench
        store = workbench.db
        permission = allow(store, 'instagram', 'ig1')
        tid = add(store)
        tkey = 'social-thread:' + tid
        original = store.get(tkey)
        assert reading.commit(store, original, permission, reading.extractive_summary(['Where is my order?']))
        def send_change(change, field='message_edit'):
            envelope = {'sender': {'id': 'visitor'}, 'recipient': {'id': 'ig1'}, **change}
            payload = {'object': 'instagram', 'entry': [{'id': 'ig1', 'changes': [{'field': field,'value': envelope}]}]}
            raw = json.dumps(payload).encode()
            sig = hmac.digest(workbench.key, raw, 'sha256').hex()
            assert workbench.client.post(ENDPOINT, content=raw,headers={'x-hub-signature-256':'sha256='+sig}).status_code == 200
        send_change({'message_edit': {'mid': 'message','num_edit': 2,'text':'Where is the tracking number?'}})
        send_change({'message_edit': {'mid': 'message','num_edit': 1,'text':'I need a refund'}})
        assert store.get(tkey)['last_message'] == 'Where is the tracking number?'
        assert not reading.commit(store, original, permission, {'status': 'ready', 'intent_label': '咨询订单'})
        asyncio.run(reading.prepare(store,'instagram','ig1',None))
        assert store.get(tkey)['reading']['intent_label'] == '查询物流'
        before_withdraw = store.get(tkey)
        send_change({'message': {'mid':'message','is_deleted':True}}, 'messages')
        add(store)
        send_change({'message_edit': {'mid':'message','num_edit':3,'text':'No longer available'}})
        assert not reading.commit(store, before_withdraw, permission, before_withdraw['reading'])
        assert store.get(tkey)['last_message'] == '[消息已撤回]'
        assert 'reading' not in store.get(tkey)
        asyncio.run(reading.prepare(store,'instagram','ig1',None))
        assert store.get(tkey)['reading']['status'] == 'empty'

    def test_facebook_early_edit_keeps_limited_content_empty(self):
        self.edit_before_original_does_not_create_or_overwrite_limited_content('facebook')

    def test_instagram_early_edit_keeps_limited_content_empty(self):
        self.edit_before_original_does_not_create_or_overwrite_limited_content('instagram')

    def edit_before_original_does_not_create_or_overwrite_limited_content(self, channel):
        workbench = self.workbench
        store = workbench.db
        tid = add(store, channel, edit_version=3, text='Sensitive body')
        assert store.get('social-thread:' + tid) is None
        add(store, channel, attachment_types=['ephemeral'], text='')
        row = store.get('social-message:' + inbox.digest(tid,'message'))
        assert row['text'] == ''
        assert reading.inbound_text([row]) == []

    def test_resumable_text_only_backfill(self):
        with TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            dbfile = tmp_path / 'social.db'
            reads = []
            def get(path, params):
                reads.append((path, params))
                if path == 'ig1/conversations':
                    return {'data':[{'id':'conversation'}], 'paging':{'next':'ignore','cursors':{'after':'next-c'}}}
                if not params.get('after'):
                    return {'data':[make_graph(), make_graph(id='unsupported',is_unsupported=True)],
                            'paging':{'next':'ignore','cursors':{'after':'next-m'}}}
                return {'data':[make_graph(id='invalid',to={'data':[{'id':'other'}]}),make_graph(id='later')]}
            store = OperationsStore('sqlite', str(dbfile))
            try:
                cursor = history.advance(store,'instagram','ig1',get,{},1)
                assert cursor['conversations_after']=='next-c' and len(reads)==1
                cursor = history.advance(store,'instagram','ig1',get,cursor,21)
                assert cursor['messages_after']=='next-m' and len(reads)==2
            finally:
                store.close()
            store = OperationsStore('sqlite', str(dbfile))
            try:
                cursor = history.advance(store,'instagram','ig1',get,cursor,41)
                tid = inbox.digest('instagram','ig1','visitor')
                assert {row['id'] for row in inbox.query_rows(store,['social-messages:'+tid],'history',20,0)} == {'a','later'}
                assert cursor['conversations_after']=='next-c' and not cursor['queue']
                assert all('attachments' not in params['fields'] for _,params in reads)
            finally:
                store.close()

    def test_graph_text_updates_only_after_separate_confirmation(self):
        workbench = self.workbench
        store = workbench.db
        original = make_graph()
        history.ingest(store,'instagram','ig1',original)
        tid = inbox.digest('instagram','ig1','visitor')
        key = 'social-message:' + inbox.digest(tid,'a')
        newer = {**original, 'message':'Where is my refund?'}
        with patch('app.social_inbox.time.time',return_value=1000):
            history.ingest(store,'instagram','ig1',newer)
            history.ingest(store,'instagram','ig1',newer)
        assert store.get(key)['text'] == original['message']
        with patch('app.social_inbox.time.time',return_value=1061):
            history.ingest(store,'instagram','ig1',newer)
        assert store.get(key)['text']==newer['message']
        history.ingest(store,'instagram','ig1',{**original,'is_deleted':True})
        history.ingest(store,'instagram','ig1',newer)
        assert store.get(key)['text']=='[消息已撤回]'

    def test_webhook_fills_image_metadata(self):
        self.webhook_after_text_catchup_adds_attachment_metadata('image')

    def test_webhook_respects_ephemeral_content(self):
        self.webhook_after_text_catchup_adds_attachment_metadata('ephemeral')

    def webhook_after_text_catchup_adds_attachment_metadata(self, kind):
        workbench = self.workbench
        store = workbench.db
        original = make_graph()
        history.ingest(store,'instagram','ig1',original)
        tid = add(store,mid='a',delivery='primary',attachment_types=[kind])
        row = store.get('social-message:' + inbox.digest(tid,'a'))
        assert row['attachment_types'] == [kind]
        assert row['text'] == (original['message'] if kind=='image' else '')
        assert not row.get('text_sync_only')

    def test_access_loss_hides_existing_reading_and_stops_collection(self):
        workbench = self.workbench
        store=workbench.db
        tid=add(store, 'facebook')
        state=allow(store,'facebook','page1', valid_until=1)
        reading.commit(store,store.get('social-thread:'+tid),state,{'status':'ready'})
        client=Mock()
        client.__enter__=Mock(return_value=client)
        client.__exit__=Mock(return_value=False)
        denied=Mock(status_code=401)
        denied.json.return_value={'error':{'code':190}}
        client.get.return_value=denied
        with patch.object(history,'credentials',return_value=('approved','v23.0','fixture',None)), \
             patch.object(history.httpx,'Client',return_value=client):
            history.sync(store,'facebook','page1')
            history.sync(store,'facebook','page1')
        assert client.get.call_count==1
        assert workbench.client.get('/review/social/threads/'+tid).json()['reading']=={'status':'blocked'}

    def test_model_requires_worker_opt_in_and_is_fenced(self):
        workbench = self.workbench
        store = workbench.db
        tid = add(store)
        allow(store,'instagram','ig1')
        settings = SimpleNamespace(llm_api_key='fixture')
        with patch.object(reading,'approved_summary',side_effect=AssertionError) as model:
            asyncio.run(reading.prepare(store,'instagram','ig1',settings))
            model.assert_not_called()
        async def loses_permission(*_):
            allow(store,'instagram','ig1',status='denied',valid_until=0)
            return {'status':'ready','intent_label':'新内容'}
        with patch.object(reading,'approved_summary',side_effect=loses_permission) as model:
            asyncio.run(reading.prepare(store,'instagram','ig1',settings,use_model=True))
            model.assert_awaited_once()
        assert store.get('social-thread:'+tid)['reading']['intent_label']=='咨询订单'

    def test_approved_model_uses_only_eligible_saved_text(self):
        workbench = self.workbench
        store = workbench.db
        tid = add(store,text='May I get a refund?')
        add(store,mid='private-once',text='Do not process this transient content',attachment_types=['ephemeral'])
        add(store,mid='brand',direction='outbound',text='We need the order number')
        allow(store,'instagram','ig1')
        settings = SimpleNamespace(llm_api_key='fixture')
        raw = json.dumps({'intent_label':'咨询退款','request':'客户咨询退款。','facts':[],
                          'deadline':'','deadline_quote':''})
        provider = SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text=raw)))
        with patch('app.llm_providers.build_llm_provider',return_value=provider):
            asyncio.run(reading.prepare(store,'instagram','ig1',settings,use_model=True))
            asyncio.run(reading.prepare(store,'instagram','ig1',settings,use_model=True))
        provider.generate_with_tools.assert_awaited_once()
        request = provider.generate_with_tools.call_args.kwargs
        assert json.loads(request['user_prompt']) == {'messages':['May I get a refund?']}
        assert request['tools'] == request['attachments'] == [] and request['max_tool_rounds'] == 0
        result = store.get('social-thread:' + tid)['reading']
        assert result['intent_label'] == '咨询退款' and result['method'] == 'approved_model'
