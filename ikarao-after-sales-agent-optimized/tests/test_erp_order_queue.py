"""Independent FIFO path with synthetic mail, responses and a durable workbench DB."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from app import customer_erp, erp_order_queue as mod, mailboxes, main, mail_sync, stored_mail
from app.erp_order_archive import OrderArchive
from app.erp_order_plan import request, apply_lookup
from app.customer_erp import ERPStore
from app.erp_order_transport import QueueTransport, _error, unpack_tool_result
from test_erp_compact_profile import EMAIL, ORDER, order_response
from test_stored_mail import login, message, offline, seed
import test_workbench


class QueueEndToEnd(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    def configured(self,stack):
        settings=replace(self.settings,lingxing_mcp_url='https://example.test/mcp',lingxing_mcp_key='fixture')
        stack.enter_context(patch.object(main,'_settings',settings))
        stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',LINGXING_ORDER_QUEUE_ENABLED='true'))
        archive=mail_sync.store()
        with mailboxes.init().connection() as db:
            binding=mailboxes.bind(mailboxes.load(db,'default'))
        with mod.bound(binding):
            store=customer_erp.store()
        queue=mod.Queue(store)
        queue.ensure()
        return archive,store,queue,{store.mailbox:(binding,store.authority)}

    def scan(self,queue,bindings,archive):
        while not queue.scan_batch(bindings,archive)[1]:
            pass

    def test_actual_background_to_profile_and_manual_fields_without_open_query(self):
        with ExitStack() as stack:
            archive,store,queue,bindings=self.configured(stack)
            client=login()
            view=seed(archive,'order',[message('current','Order '+ORDER+'. My machine stopped working.')])
            stored_mail.process(archive,queue_chinese=False)
            url='/review/threads/order/customer-profile'
            self.assertEqual(client.get(url).json()['profile']['product_summary'],{'order_number':ORDER})
            with patch.object(customer_erp,'backend',side_effect=AssertionError('legacy provider')):
                with mod.bound(bindings[store.mailbox][0]):
                    asyncio.run(stored_mail.enrich_profile(archive))
            self.scan(queue,bindings,archive)
            action=AsyncMock(return_value=({'list':[order_response()],'total':1},None))
            transport=QueueTransport(bindings[store.mailbox][0].settings)
            transport.initialize=AsyncMock(return_value=None)
            transport.action=action
            self.assertTrue(asyncio.run(mod.dispatch_once(queue,bindings,{store.issuer:transport})))
            action.assert_awaited_once()
            self.assertEqual(OrderArchive(store,EMAIL).read(ORDER)['model'],'Break X1')
            self.assertIsNone(OrderArchive(store,EMAIL).read(ORDER).get('ship_serial'))
            with ExitStack() as guard:
                offline(guard)
                for _ in range(2):
                    data=client.get(url).json()
                    self.assertEqual(data['profile']['product_summary'],{'order_number':ORDER,'product':'Break X1','channel':'Shopify'})
                    self.assertEqual(data['erp']['orders'][0]['serial_numbers'],[])
            with patch.object(customer_erp,'backend',side_effect=AssertionError('legacy provider')):
                result=client.put(url,json={'email':EMAIL,'confirmed':True,'revision':data['profile']['revision'],
                    'fields':{'channel':'Amazon','phone':'+1 234 555 0100','order_number':ORDER},'purchases':[],
                    'inquiry':{'revision':data['inquiry']['revision'],'models':['Shell S3']}})
                self.assertEqual(result.status_code,200,result.text)
                profile=client.get(url).json()['profile']['product_summary']
                self.assertEqual(profile['channel'],'Amazon')
                self.assertEqual(profile['product'],'Shell S3')
                self.assertEqual(profile['phone'],'+1 234 555 0100')
            action.assert_awaited_once()
            self.assertEqual(asyncio.run(customer_erp.current(view))['orders'][0]['match_status'],'confirmed')

    def test_old_pending_and_eight_orders_but_no_notices_or_confirmed_ad(self):
        with ExitStack() as stack:
            archive,store,queue,bindings=self.configured(stack)
            seed(archive,'older',[message('old','Order IKA80011 needs help.',45)])
            text=' '.join('Order IKA8%04d.' % i for i in range(20,28))
            seed(archive,'many',[message('m',text)])
            seed(archive,'replied',[message('r','Order IKA80012.')],state='replied')
            seed(archive,'away',[message('away','Order IKA80013. I am out of the office.',)])
            seed(archive,'ad',[message('ad','Buy our event packages for Order IKA80014.')])
            with archive.connection() as db:
                row=db.execute("SELECT summary FROM mail_threads WHERE id='ad'").fetchone()
                payload=json.loads(row[0]);payload['ad_input']='fixture-ad';payload['ad_decision']={'status':'ready','kind':'pure_promotion','key':'fixture-ad','mid':'ad'}
                db.execute("UPDATE mail_threads SET summary=? WHERE id='ad'",(json.dumps(payload),))
                db.execute("UPDATE mail_threads SET summary=json_set(summary,'$.priority_code','away_receipt','$.priority_message_id','away') WHERE id='away'")
            self.scan(queue,bindings,archive)
            with store.db() as db:
                found={r[0] for r in db.execute('SELECT order_id FROM erp_lookup_job')}
            self.assertEqual(found,{'IKA80011',*('IKA8%04d' % i for i in range(20,28))})

    def test_mailbox_or_reply_changes_before_business_dispatch(self):
        with ExitStack() as stack:
            archive,store,queue,bindings=self.configured(stack)
            seed(archive,'order',[message('current','Order '+ORDER+'. My machine stopped working.')])
            self.scan(queue,bindings,archive)
            transport=QueueTransport(bindings[store.mailbox][0].settings)
            async def changed():
                with archive.connection() as db:
                    db.execute("UPDATE mail_threads SET state='replied' WHERE id='order'")
                return None
            transport.initialize=AsyncMock(side_effect=changed)
            transport.action=AsyncMock(side_effect=AssertionError('must not dispatch'))
            self.assertTrue(asyncio.run(mod.dispatch_once(queue,bindings,{store.issuer:transport})))
            transport.action.assert_not_awaited()
            with store.db() as db:
                self.assertEqual(tuple(db.execute('SELECT status,attempts FROM erp_lookup_job').fetchone()),('inactive',0))


class DurableBudgetTests(unittest.TestCase):
    def test_two_instances_serialize_and_retry_wait_does_not_block_other_orders(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'erp.db'
            a=ERPStore(path,'a@example.test',issuer='a',authority='a')
            b=ERPStore(path,'b@example.test',issuer='b',authority='b')
            left,right=mod.Queue(a),mod.Queue(b)
            left.ensure();right.ensure()
            clock=[1000.0]
            with patch('app.erp_order_queue.time.time',side_effect=lambda:clock[0]):
                left.enqueue(a,EMAIL,'scope',['IKA100001','IKA100002'],set(),'t','r')
                right.enqueue(b,EMAIL,'scope',['IKA100003'],set(),'t','r')
                first=left.claim(['a','b'])
                self.assertIsNone(right.claim(['a','b']))
                progress=json.loads(first['progress']);tool,_=request(first['order_id'],progress)
                self.assertEqual(left.start(first,progress,tool),1)
                self.assertIsNone(right.claim(['a','b']))
                left.finish(first,a,progress,'retry',{'category':'rate_limited','retry_after':10},tool=tool)
                clock[0]=1001.19
                self.assertIsNone(right.claim(['a','b']))
                clock[0]=1001.21
                next_job=right.claim(['a','b'])
                self.assertEqual(next_job['order_id'],'IKA100003')
                self.assertIsNone(left.claim(['a','b']))
                progress=json.loads(next_job['progress']);tool,_=request(next_job['order_id'],progress)
                self.assertEqual(right.start(next_job,progress,tool),1)
                right.finish(next_job,b,progress,'failed',{'category':'query_failed'},tool=tool)
                clock[0]=1010.01
                self.assertEqual(left.claim(['a','b'])['order_id'],'IKA100001')

    def test_incomplete_and_cross_store_results_never_durable(self):
        from app.erp_order_plan import initial
        progress=initial(ORDER)
        state,verified=apply_lookup(progress,ORDER,EMAIL,1,{'list':[order_response(),order_response(shop='other')],'total':2},{},1000)
        self.assertEqual(state,'needs_confirmation')
        self.assertIsNone(verified)
        progress=initial(ORDER)
        for attempt in range(1,4):
            state,verified=apply_lookup(progress,ORDER,EMAIL,attempt,{'list':[order_response()],'total':90},{},1000)
            self.assertIsNone(verified)
        self.assertEqual(state,'needs_confirmation')


class TransportTests(unittest.TestCase):
    def test_explicit_rate_errors_and_nested_business_fields(self):
        self.assertEqual(_error(http=429,message='Unauthorized') ['category'],'rate_limited')
        self.assertEqual(_error(http=403,request_id='429') ['category'],'permission_denied')
        payload={'isError':True,'structuredContent':{'code':0,'data':{'code':429,'msg':'频控','retry_after':5}}}
        result,error=unpack_tool_result(payload)
        self.assertIsNone(result)
        self.assertEqual((error['category'],error['business_code'],error['retry_after']),('rate_limited','429',5))
        payload={'structuredContent':{'code':0,'data':{'code':0,'data':{'total':0,'list':[]}}}}
        self.assertEqual(unpack_tool_result(payload),({'total':0,'list':[]},None))

    def test_rpc_one_action_no_hidden_retry(self):
        from types import SimpleNamespace
        settings=SimpleNamespace(lingxing_mcp_url='https://example.test/mcp',lingxing_mcp_key='test',lingxing_mcp_auth_header='X-Mcp-Key')
        transport=QueueTransport(settings)
        async def fake(payload):
            if payload['method']=='notifications/initialized':
                return 202,{},''
            if payload['method']=='initialize':
                return 200,{},json.dumps({'jsonrpc':'2.0','id':payload['id'],'result':{}})
            response={'jsonrpc':'2.0','id':payload['id'],'error':{'code':-32000,'data':{'code':429,'retry_after':9,'message':'rate limited'}}}
            return 200,{},json.dumps(response)
        transport.client._post_raw=AsyncMock(side_effect=fake)
        async def check():
            self.assertIsNone(await transport.initialize())
            _,error=await transport.action('multiplatform_order_v2_list',{})
            self.assertEqual(error['retry_after'],9)
            self.assertEqual(error['category'],'rate_limited')
        asyncio.run(check())
        self.assertEqual([c.args[0]['method'] for c in transport.client._post_raw.await_args_list],
                         ['initialize','notifications/initialized','tools/call'])
