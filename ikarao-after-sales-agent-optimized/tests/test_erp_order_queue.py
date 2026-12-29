"""Independent FIFO path with synthetic mail, responses and a durable workbench DB."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import time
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


def schema_for(tool,properties=None):
    if properties is None:
        properties={'offset':{'type':'integer','minimum':0},'length':{'type':'integer','maximum':50},
                    'list_query_type':{'type':'integer','enum':[1]},'search_field':{'type':'string','enum':['platform_order_name','reference_no']},
                    'search_value':{'type':'array','items':{'type':'string'}}}
    return {'toolId':tool,'toolType':'read','inputSchema':{'type':'object','properties':properties,
             'additionalProperties':False,'required':list(properties)}}


def rpc_result(payload,data,*,headers=None,code=1):
    body={'jsonrpc':'2.0','id':payload['id'],'result':{'content':[{'type':'text','text':json.dumps({'code':code,'data':data,'success':code==1})}]}}
    return 200,headers or {},json.dumps(body)


def fixture_provider(action_data,*,headers=None):
    async def reply(payload):
        method=payload['method']
        if method=='initialize':
            return 200,{},json.dumps({'jsonrpc':'2.0','id':payload['id'],'result':{}})
        if method=='notifications/initialized':
            return 202,{},''
        name=payload['params']['name']
        tool=payload['params']['arguments']['toolId']
        if name=='search':
            return rpc_result(payload,schema_for(tool))
        if name=='action':
            return rpc_result(payload,action_data,headers=headers)
        raise AssertionError(name)
    return reply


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
            transport=QueueTransport(bindings[store.mailbox][0].settings)
            transport.client._post_raw=AsyncMock(side_effect=fixture_provider({'list':[order_response()],'total':1}))
            with patch.object(mod,'INTERVAL',.02):
                self.assertTrue(asyncio.run(mod.dispatch_once(queue,bindings,{store.issuer:transport})))
            self.assertEqual([c.args[0]['params'].get('name',c.args[0]['method']) for c in transport.client._post_raw.await_args_list],
                             ['initialize','notifications/initialized','search','action'])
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
            self.assertEqual(transport.client._post_raw.await_count,4)
            self.assertEqual(asyncio.run(customer_erp.current(view))['orders'][0]['match_status'],'confirmed')

    def test_queue_mode_does_not_allow_diagnostic_or_agent_bypass(self):
        from app import diagnostics
        from app.agent_runner import AfterSalesAgentRunner
        with ExitStack() as stack:
            _,store,_,bindings=self.configured(stack)
            settings=bindings[store.mailbox][0].settings
            with patch.object(diagnostics,'RemoteMCPClient',side_effect=AssertionError('diagnostics bypass')):
                result=asyncio.run(diagnostics.check_connection(settings,'lingxing',AsyncMock()))
            self.assertEqual(result['status'],'configured_unchecked')
            # Guard the normal tool entry directly without constructing an LLM.
            runner=object.__new__(AfterSalesAgentRunner)
            runner.settings=settings
            for name in ('query_order_by_id_or_email','query_logistics_tracking','query_after_sales_work_orders'):
                result=asyncio.run(runner._execute_tool(name,{}))
                self.assertEqual(result['status'],'manual_verification')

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

    def run_case(self,reply,*,real_interval=False,attempts=0):
        with ExitStack() as stack:
            archive,store,queue,bindings=self.configured(stack)
            seed(archive,'order',[message('current','Order '+ORDER+'. My machine stopped working.')])
            self.scan(queue,bindings,archive)
            if attempts:
                with store.db() as db:
                    db.execute('UPDATE erp_lookup_job SET attempts=?',(attempts,))
            transport=QueueTransport(bindings[store.mailbox][0].settings)
            calls=[]
            async def call(payload):
                started=time.time()
                result=await reply(payload)
                calls.append((payload['params'].get('name',payload['method']),started,time.time(),payload))
                return result
            transport.client._post_raw=AsyncMock(side_effect=call)
            if not real_interval:
                stack.enter_context(patch.object(mod,'INTERVAL',.02))
            self.assertTrue(asyncio.run(mod.dispatch_once(queue,bindings,{store.issuer:transport})))
            with store.db() as db:
                row=dict(db.execute('SELECT * FROM erp_lookup_job').fetchone())
                events=[dict(r) for r in db.execute('SELECT * FROM erp_lookup_http_event ORDER BY id')]
                budget=dict(db.execute('SELECT * FROM erp_lookup_budget').fetchone())
            saved=OrderArchive(store,EMAIL).read(ORDER)
            return row,events,budget,calls,saved

    def test_real_five_second_gap_and_successful_action_wait(self):
        result=self.run_case(fixture_provider({'list':[order_response()],'total':1},headers={'retry-after':'11'}),real_interval=True,attempts=2)
        row,events,budget,calls,saved=result
        self.assertEqual([c[0] for c in calls],['initialize','notifications/initialized','search','action'])
        for previous,current in zip(calls,calls[1:]):
            self.assertGreaterEqual(current[1]-previous[2],5)
        self.assertEqual(row['attempts'],3)
        self.assertEqual(saved['model'],'Break X1')
        self.assertEqual(row['status'],'success')
        self.assertEqual(json.loads(events[-1]['evidence'])['wait_sources'][0]['field'],'header.retry-after')
        self.assertGreaterEqual(budget['retry_at']-events[-1]['finished'],11)
        self.assertEqual(calls[2][3]['params']['arguments'],{'toolId':'multiplatform_order_v2_list'})

    def test_schema_mismatch_no_action_and_bounded_setup(self):
        async def reply(payload):
            if payload['params'].get('name')=='search':
                return rpc_result(payload,schema_for('multiplatform_order_v2_list',{'offset':{'type':'string'}}))
            return await fixture_provider({})(payload)
        row,events,_,calls,_=self.run_case(reply)
        self.assertEqual([c[0] for c in calls],['initialize','notifications/initialized','search'])
        self.assertEqual((row['attempts'],row['setup_failures'],row['status']),(0,1,'retry'))
        self.assertEqual(json.loads(row['error'])['category'],'schema_mismatch')
        self.assertGreaterEqual(row['due']-row['updated'],5)

    def test_search_wait_stops_before_action(self):
        async def reply(payload):
            if payload['params'].get('name')=='search':
                return rpc_result(payload,schema_for('multiplatform_order_v2_list'),headers={'retry-after':'75'})
            return await fixture_provider({})(payload)
        row,events,budget,calls,_=self.run_case(reply)
        self.assertEqual((row['attempts'],row['setup_failures']),(0,1))
        self.assertEqual([c[0] for c in calls],['initialize','notifications/initialized','search'])
        self.assertGreaterEqual(budget['retry_at']-events[-1]['finished'],75)

    def test_initialize_202_explicit_wait_stops_before_search(self):
        async def reply(payload):
            if payload['method']=='notifications/initialized':
                return 202,{'retry-after':'90'},''
            return await fixture_provider({})(payload)
        row,events,budget,calls,_=self.run_case(reply)
        self.assertEqual([c[0] for c in calls],['initialize','notifications/initialized'])
        self.assertEqual(row['attempts'],0)
        self.assertGreaterEqual(budget['retry_at']-events[-1]['finished'],90)

    def test_102_search_does_not_action_or_leak_unknown_message(self):
        async def reply(payload):
            if payload['params'].get('name')=='search':
                body={'jsonrpc':'2.0','id':payload['id'],'result':{'structuredContent':{'code':102,'success':False,'msg':'工具参数已变更 Jane Syntheticname','retry_after':12}}}
                return 200,{},json.dumps(body)
            return await fixture_provider({})(payload)
        row,events,budget,calls,_=self.run_case(reply)
        self.assertEqual(row['attempts'],0)
        self.assertEqual(len(calls),3)
        evidence=json.loads(events[-1]['evidence'])
        self.assertEqual(evidence['business_code'],'102')
        self.assertIn('工具参数已变更',evidence['error_evidence']['matched_phrases'])
        self.assertNotIn('Jane',events[-1]['evidence'])
        self.assertEqual(evidence['wait_sources'][0]['field'],'body.result.structuredContent.retry_after')
        self.assertGreaterEqual(budget['retry_at']-events[-1]['finished'],12)

    def test_reply_during_schema_response_does_not_consume_action(self):
        with ExitStack() as stack:
            archive,store,queue,bindings=self.configured(stack)
            seed(archive,'order',[message('current','Order '+ORDER+'. My machine stopped working.')])
            self.scan(queue,bindings,archive)
            transport=QueueTransport(bindings[store.mailbox][0].settings)
            async def reply(payload):
                response=await fixture_provider({})(payload)
                if payload['params'].get('name')=='search':
                    with archive.connection() as db:
                        db.execute("UPDATE mail_threads SET state='replied' WHERE id='order'")
                return response
            transport.client._post_raw=AsyncMock(side_effect=reply)
            with patch.object(mod,'INTERVAL',.02):
                self.assertTrue(asyncio.run(mod.dispatch_once(queue,bindings,{store.issuer:transport})))
            with store.db() as db:
                self.assertEqual(tuple(db.execute('SELECT status,attempts FROM erp_lookup_job').fetchone()),('inactive',0))
                self.assertEqual(db.execute('SELECT count(*) FROM erp_lookup_event').fetchone()[0],0)
            self.assertEqual(transport.client._post_raw.await_count,3)

    def test_setup_failure_stops_after_three_without_consuming_order(self):
        with ExitStack() as stack:
            archive,store,queue,bindings=self.configured(stack)
            seed(archive,'order',[message('current','Order '+ORDER+'. My machine stopped working.')])
            self.scan(queue,bindings,archive)
            transport=QueueTransport(bindings[store.mailbox][0].settings)
            async def reply(payload):
                if payload['params'].get('name')=='search':
                    return rpc_result(payload,schema_for('multiplatform_order_v2_list',{'offset':{'type':'string'}}))
                return await fixture_provider({})(payload)
            transport.client._post_raw=AsyncMock(side_effect=reply)
            transports={store.issuer:transport}
            with patch.object(mod,'INTERVAL',.02):
                for index in range(3):
                    self.assertTrue(asyncio.run(mod.dispatch_once(queue,bindings,transports)))
                    with store.db() as db:
                        row=db.execute('SELECT * FROM erp_lookup_job').fetchone()
                        self.assertEqual((row['attempts'],row['setup_failures']),(0,index+1))
                        if index<2:
                            self.assertGreaterEqual(row['due']-row['updated'],5*(2**index))
                        # Advance fixture's due windows without real sleeping.
                        db.execute('UPDATE erp_lookup_job SET due=0')
                        db.execute('UPDATE erp_lookup_global SET next_start=0')
                        db.execute('UPDATE erp_lookup_budget SET next_start=0')
                self.assertFalse(asyncio.run(mod.dispatch_once(queue,bindings,transports)))
            with store.db() as db:
                self.assertEqual(tuple(db.execute('SELECT status,attempts,setup_failures FROM erp_lookup_job').fetchone()),('failed',0,3))
            self.assertEqual(sum(c.args[0]['params'].get('name')=='search' for c in transport.client._post_raw.await_args_list),3)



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
                clock[0]=1004.99
                self.assertIsNone(right.claim(['a','b']))
                clock[0]=1005.01
                next_job=right.claim(['a','b'])
                self.assertEqual(next_job['order_id'],'IKA100003')
                self.assertIsNone(left.claim(['a','b']))
                progress=json.loads(next_job['progress']);tool,_=request(next_job['order_id'],progress)
                self.assertEqual(right.start(next_job,progress,tool),1)
                right.finish(next_job,b,progress,'failed',{'category':'query_failed'},tool=tool)
                clock[0]=1010.02
                self.assertEqual(left.claim(['a','b'])['order_id'],'IKA100001')

    def test_cross_issuer_completion_gate_action_budget_and_abort(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'erp.db'
            a=ERPStore(path,'a@example.test',issuer='a',authority='a')
            b=ERPStore(path,'b@example.test',issuer='b',authority='b')
            left,right=mod.Queue(a),mod.Queue(b)
            left.ensure();right.ensure()
            clock=[1000.0]
            with patch('app.erp_order_queue.time.time',side_effect=lambda:clock[0]):
                left.enqueue(a,EMAIL,'scope',['IKA100001'],set(),'t','r')
                right.enqueue(b,EMAIL,'scope',['IKA100002'],set(),'t','r')
                job=left.claim(['a','b']);progress=json.loads(job['progress']);tool,_=request(job['order_id'],progress)
                _,event,attempt=left.http_gate(job,'search',tool,progress)
                self.assertIsNone(attempt)
                clock[0]=1007
                left.http_complete(job,event,clock[0],{'category':'ok'})
                self.assertEqual(left.http_gate(job,'action',tool,progress),(5,None,None))
                self.assertIsNone(right.claim(['a','b']))
                clock[0]=1012
                _,event,attempt=left.http_gate(job,'action',tool,progress)
                self.assertEqual(attempt,1)
                left.cancel_http_reservation(job,event,attempt)
                with a.db() as db:
                    self.assertEqual(db.execute('SELECT attempts FROM erp_lookup_job WHERE id=?',(job['id'],)).fetchone()[0],0)
                    self.assertEqual(db.execute('SELECT count(*) FROM erp_lookup_event').fetchone()[0],0)
                _,event,attempt=left.http_gate(job,'action',tool,progress)
                self.assertEqual(attempt,1)
                clock[0]=1018
                left.http_complete(job,event,clock[0],{'category':'query_failed'})
                left.finish(job,a,progress,'retry',{'category':'query_failed'},tool=tool)
                with a.db() as db:
                    self.assertEqual(db.execute('SELECT due FROM erp_lookup_job WHERE id=?',(job['id'],)).fetchone()[0],1023)
                clock[0]=1022.99
                self.assertIsNone(right.claim(['b']))
                clock[0]=1023
                second=right.claim(['b']);self.assertIsNotNone(second)
                right.finish(second,b,json.loads(second['progress']),'inactive')
                clock[0]=1028
                job=left.claim(['a']);progress=json.loads(job['progress'])
                _,event,attempt=left.http_gate(job,'action',tool,progress)
                self.assertEqual(attempt,2)
                clock[0]=1030
                left.http_complete(job,event,clock[0],{'category':'query_failed'})
                left.finish(job,a,progress,'retry',{'category':'query_failed'},tool=tool)
                clock[0]=1039.99
                self.assertIsNone(left.claim(['a']))
                clock[0]=1040
                job=left.claim(['a']);self.assertIsNotNone(job)
                _,event,attempt=left.http_gate(job,'action',tool,progress)
                self.assertEqual(attempt,3)
                clock[0]=1041
                left.http_complete(job,event,clock[0],{'category':'query_failed'})
                left.finish(job,a,progress,'retry',{'category':'query_failed'},tool=tool)
                clock[0]=10000
                self.assertIsNone(right.claim(['a']))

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
            if payload['params']['name']=='search':
                return rpc_result(payload,schema_for(payload['params']['arguments']['toolId'],{}))
            response={'jsonrpc':'2.0','id':payload['id'],'error':{'code':-32000,'data':{'code':429,'retry_after':9,'message':'rate limited'}}}
            return 200,{},json.dumps(response)
        transport.client._post_raw=AsyncMock(side_effect=fake)
        async def check():
            self.assertIsNone(await transport.initialize())
            self.assertIsNone(await transport.prepare_tool('multiplatform_order_v2_list',{}))
            _,error=await transport.action('multiplatform_order_v2_list',{})
            self.assertEqual(error['retry_after'],9)
            self.assertEqual(error['category'],'rate_limited')
        asyncio.run(check())
        self.assertEqual([c.args[0]['method'] for c in transport.client._post_raw.await_args_list],
                         ['initialize','notifications/initialized','tools/call','tools/call'])


    def test_metadata_session_scope_and_exact_help_fallback(self):
        from types import SimpleNamespace
        settings=SimpleNamespace(lingxing_mcp_url='https://example.test/mcp',lingxing_mcp_key='test',lingxing_mcp_auth_header='X-Mcp-Key')
        transport=QueueTransport(settings)
        calls=[]
        first='multiplatform_order_v2_list'
        second='amazon_sales_order_list'
        async def fake(payload):
            name=payload['params'].get('name',payload['method']);calls.append(name)
            if name=='initialize':
                return 200,{'mcp-session-id':'fixture-session'},json.dumps({'jsonrpc':'2.0','id':payload['id'],'result':{}})
            if name=='notifications/initialized':return 202,{},''
            args=payload['params']['arguments']
            if name=='help':
                self.assertEqual(args['query'],first)
                return rpc_result(payload,{'tools':[{'toolId':first,'toolType':'read'}]})
            if name=='search':
                if calls.count('search')==1:
                    return rpc_result(payload,{'tools':[]})
                return rpc_result(payload,schema_for(args['toolId'],{}))
            return rpc_result(payload,{'list':[],'total':0})
        transport.client._post_raw=AsyncMock(side_effect=fake)
        async def run():
            self.assertIsNone(await transport.initialize())
            self.assertIsNone(await transport.prepare_tool(first,{}))
            self.assertIsNone((await transport.action(first,{}))[1])
            self.assertIsNone(await transport.prepare_tool(first,{}))
            self.assertIsNone((await transport.action(first,{}))[1])
            self.assertIsNone(await transport.prepare_tool(second,{}))
            self.assertIsNone((await transport.action(second,{}))[1])
            self.assertIsNone(await transport.prepare_tool(first,{}))
            self.assertIsNone((await transport.action(first,{}))[1])
            transport.reset_session()
            self.assertIsNone(await transport.initialize())
            self.assertIsNone(await transport.prepare_tool(first,{}))
        asyncio.run(run())
        self.assertEqual(calls,['initialize','notifications/initialized','search','help','search','action','action',
                                'search','action','search','action','initialize','notifications/initialized','search'])

    def test_no_session_refetch_and_reject_wrong_type_remote_reference(self):
        from types import SimpleNamespace
        settings=SimpleNamespace(lingxing_mcp_url='https://example.test/mcp',lingxing_mcp_key='test',lingxing_mcp_auth_header='X-Mcp-Key')
        transport=QueueTransport(settings)
        tool='multiplatform_order_v2_list'
        responses=[]
        async def fake(payload):
            name=payload['params'].get('name',payload['method']);responses.append(name)
            if name=='search':
                return rpc_result(payload,schema_for(tool,{}))
            return rpc_result(payload,{'list':[],'total':0})
        transport.client._post_raw=AsyncMock(side_effect=fake)
        async def run():
            for _ in range(2):
                self.assertIsNone(await transport.prepare_tool(tool,{}))
                self.assertIsNone((await transport.action(tool,{}))[1])
            self.assertEqual((await transport.action(tool,{}))[1]['category'],'schema_unavailable')
        asyncio.run(run())
        self.assertEqual(responses,['search','action','search','action'])
        from app.erp_order_transport import _current_schema
        write={**schema_for(tool,{}),'toolType':'write'}
        remote=schema_for(tool,{'a':{'$ref':'https://example.test/unsafe'}})
        self.assertIsNone(_current_schema(write,tool))
        self.assertIsNone(_current_schema(remote,tool))
