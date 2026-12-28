"""Mail profile uses exact, background-prepared order evidence. All orders are synthetic."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import company_device_lookup, customer_erp, erp_compact_profile, mailboxes, mail_sync, main, stored_mail
from app.lingxing_client import LingxingClient
from app.lingxing_mcp_service import LingxingMCPService, sanitize_multiplatform_order
from test_stored_mail import login, message, offline, seed
import test_workbench

ORDER = 'IKA80004'
EMAIL = 'guest@example.test'
SERIAL = 'BKX1f14820573619'
ACTIVATED = '2026-02-02 07:04:37'


def order_response(*, shop='test-shop', buyer=EMAIL, quantity=1):
    return {
        'platform_name':'Shopify', 'store_name':'Test Shop', 'store_id':shop,
        'buyer_email':buyer, 'tracking_no':'NEVER_IN_COMPACT_DATA',
        'order_total_amount':'TEST_AMOUNT',
        'order_platform':[{'platform_order_name':ORDER, 'platform_order_no':'5500000000123'}],
        'order_item':[{'id':'line1', 'local_sku':'test-speaker', 'product_name':'Break X1', 'quantity':quantity}],
        'device_sn':SERIAL,  # An order-level field cannot prove fulfillment.
    }


def outgoing_unit(**updates):
    return {'status':'shipped','order_number':ORDER,'store_id':'test-shop','order_line_id':'line1',
            'sku':'test-speaker','outbound_id':'outbound-fixture','outbound_line_id':'warehouse-line1',
            'serial_number':SERIAL,**updates}


class OrderProjectionTests(unittest.TestCase):
    def project(self,*rows):
        return erp_compact_profile.verified_orders(rows,[ORDER],EMAIL,{},None)

    def test_exact_number_and_line_binding_with_machine_serial(self):
        row = sanitize_multiplatform_order(order_response())
        self.assertEqual(self.project(row)[ORDER]['channel'],'Shopify')
        self.assertEqual(self.project(row)[ORDER]['model'],'Break X1')
        self.assertNotIn('serial_number',self.project(row)[ORDER])
        row['_verified_outbound_units'] = [outgoing_unit()]
        self.assertEqual(self.project(row)[ORDER]['serial_number'],SERIAL)

        for change in ({'order_number':'IKA80005'}, {'store_id':'different-shop'},
                       {'order_line_id':'line2'}, {'sku':'wrong'}, {'outbound_line_id':''},
                       {'status':'pending'}, {'serial_number':'BKX1'}):
            with self.subTest(change=change):
                row['_verified_outbound_units'] = [outgoing_unit(**change)]
                self.assertNotIn('serial_number',self.project(row)[ORDER])

    def test_cross_store_foreign_buyer_and_reference_only_never_project(self):
        good = sanitize_multiplatform_order(order_response())
        foreign = sanitize_multiplatform_order(order_response(buyer='another@example.test'))
        other_shop = sanitize_multiplatform_order(order_response(shop='other-shop'))
        self.assertEqual(self.project(good,other_shop),{})
        self.assertEqual(self.project(foreign),{})
        recipient = order_response(buyer='')
        recipient['email'] = EMAIL
        self.assertEqual(self.project(sanitize_multiplatform_order(recipient)),{})
        contradictory = order_response()
        contradictory['buyer_info'] = {'email': 'another@example.test'}
        conflicting_row = sanitize_multiplatform_order(contradictory)
        self.assertEqual(self.project(conflicting_row), {})
        self.assertEqual(self.project(conflicting_row, good), {})
        self.assertEqual(self.project({**good,'_profile_order_numbers':[]}),{})
        self.assertEqual(self.project({**good,'platform_order_no':'IKA80005'}),{})
        incorrect_line = order_response()
        incorrect_line['order_item'][0]['store_id']='other-shop'
        self.assertFalse(self.project(sanitize_multiplatform_order(incorrect_line))[ORDER]['model'])

    def test_split_pack_and_multi_unit_cannot_supply_a_single_sn(self):
        multiple = sanitize_multiplatform_order(order_response(quantity=2))
        multiple['_verified_outbound_units']=[outgoing_unit()]
        self.assertNotIn('serial_number',self.project(multiple)[ORDER])
        one = sanitize_multiplatform_order(order_response())
        one['_verified_outbound_units']=[outgoing_unit()]
        self.assertNotIn('serial_number',self.project(one,one)[ORDER])
        merged = order_response()
        merged['order_platform'].append({'platform_order_name':'IKA80005','platform_order_no':'5500000000999'})
        merged['order_item'] += [{'id':'line2','local_sku':'other','product_name':'Shell S3','quantity':1}]
        row = sanitize_multiplatform_order(merged)
        self.assertFalse(self.project(row)[ORDER]['model'])
        merged['order_item'][0]['platform_order_no']='5500000000123'
        merged['order_item'][1]['platform_order_name']='IKA80005'
        self.assertEqual(self.project(sanitize_multiplatform_order(merged))[ORDER]['model'],'Break X1')

    def test_mcp_exact_order_shield_keeps_private_metadata_out_of_ordinary_response(self):
        adapter = LingxingMCPService(None)
        adapter._call_readonly_action = AsyncMock(side_effect=[
            {'ok':True, 'payload':{'total':'1','list':[{'order_platform':[{'platform_order_name':'IKA80005'}]}]}},
            {'ok':True, 'payload':{'total':'1','list':[order_response()]}},
        ])
        result = asyncio.run(adapter.query_profile_orders(ORDER))
        self.assertTrue(result['coverage_complete'])
        self.assertEqual(result['orders'][0]['platform_order_no'], ORDER)
        self.assertEqual(result['orders'][0]['_profile_order_numbers'], [ORDER,'5500000000123'])
        adapter._call_readonly_action = AsyncMock(return_value={'ok':True,'payload':{'total':'1','list':[order_response()]}})
        ordinary = asyncio.run(adapter.query_order_by_id_or_email(order_id=ORDER))
        self.assertNotIn('_profile_',json.dumps(ordinary))

    def test_openapi_profile_lookup_requires_complete_order_coverage(self):
        service = LingxingClient('fixture', 'fixture')
        with patch.object(service, '_get_access_token', AsyncMock(return_value='fixture')), \
                patch.object(service, '_build_signed_query', return_value={}), \
                patch('httpx.AsyncClient') as client:
            post = client.return_value.__aenter__.return_value.post
            post.return_value = Mock()
            data = post.return_value.json
            data.return_value = {'code': 0, 'data': {'list': [order_response()]}}
            incomplete = asyncio.run(service.query_profile_orders(ORDER))
            self.assertFalse(incomplete['coverage_complete'])
            data.return_value['data']['total'] = '0'
            self.assertFalse(asyncio.run(service.query_profile_orders(ORDER))['coverage_complete'])
            data.return_value['data']['total'] = '1'
            self.assertTrue(asyncio.run(service.query_profile_orders(ORDER))['coverage_complete'])
            data.return_value = {'code': 0, 'data': {'list': []}}
            self.assertEqual(asyncio.run(service.query_profile_orders(ORDER))['status'], 'query_failed')


class OrderProfileEndToEnd(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    @patch.dict(os.environ,LINGXING_ORDER_QUEUE_ENABLED='false')
    def test_background_order_to_profile_no_network_on_open_reopen_and_activation(self):
        settings = replace(self.settings,lingxing_mcp_key='synthetic',
                           lingxing_mcp_url='https://example.test/mcp')
        cfg = dict(environment='test',url='https://admin-api-test.ikarao.com/sysDevice/list',mailbox_ids=['default'])
        row = sanitize_multiplatform_order(order_response())
        row['_verified_outbound_units'] = [outgoing_unit()]
        transport = AsyncMock(return_value={'status':'found','orders':[row],'coverage_complete':True})
        service = type('TestOrderSource',(),{'query_profile_orders':transport})()
        with ExitStack() as stack:
            stack.enter_context(patch.object(main,'_settings',settings))
            stack.enter_context(patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true',
                COMPANY_SN_LOOKUP_CONFIG=json.dumps(cfg),COMPANY_SN_LOOKUP_TOKEN='synthetic'))
            stack.enter_context(patch.object(customer_erp,'backend',return_value=service))
            enable_activation = stack.enter_context(patch.object(company_device_lookup,'activation_provider',
                return_value={'status':'found','first_activated_at':ACTIVATED}))
            client = login()
            archive = mail_sync.store()
            seed(archive,'case-order',[message('cur','Order '+ORDER+'. My machine has stopped working.')])
            url = '/review/threads/case-order/customer-profile'
            self.assertTrue(stored_mail.process(archive,queue_chinese=False))
            before = client.get(url).json()
            self.assertEqual(before['profile']['product_summary'],{'order_number':ORDER})
            transport.assert_not_awaited()
            with mailboxes.init().connection() as db:
                token = mailboxes.current.set(mailboxes.bind(mailboxes.load(db,'default')))
            try:
                asyncio.run(stored_mail.enrich_profile(archive))
            finally:
                mailboxes.current.reset(token)
            transport.assert_awaited_once_with(order_id=ORDER)
            enable_activation.assert_called_once_with(cfg,SERIAL)

            with ExitStack() as read_guard:
                offline(read_guard)
                with customer_erp.store(settings).db() as db:
                    db.execute('UPDATE erp_cache SET expires=0')
                for _ in range(2):
                    response = client.get(url)
                    self.assertEqual(response.status_code,200,response.text)
                    data = response.json()
                    self.assertEqual(data['profile']['product_summary'],
                        {'order_number':ORDER,'product':'Break X1','channel':'Shopify','serial_number':SERIAL})
                    self.assertEqual(data['activation']['first_activated_at'],ACTIVATED)
                    self.assertNotIn('_compact_',json.dumps(data))
                    self.assertNotIn('warehouse-line1',json.dumps(data))
                    self.assertNotIn('TEST_AMOUNT',json.dumps(data))
                self.assertEqual(enable_activation.call_count,1)

                disabled=replace(settings,lingxing_mcp_key='')
                with patch.object(main,'_settings',disabled):
                    response=client.get(url)
                self.assertEqual(response.json()['profile']['product_summary'],{'order_number':ORDER})
                with patch.object(main,'_settings',replace(settings,lingxing_mcp_key='another-authorization')):
                    response=client.get(url)
                self.assertEqual(response.json()['profile']['product_summary'],{'order_number':ORDER})

    def test_backfill_only_requeues_recent_archived_orders(self):
        with patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'):
            archive=mail_sync.store()
            for thread,order,age in [('order',ORDER,1),('no-order','',0),('old-order',ORDER,31)]:
                view=seed(archive,thread,[message('m',('Order '+order) if order else 'General question',age)])
                with archive.connection() as db:
                    db.execute("UPDATE mail_threads SET summary=json_set(summary,'$.order_hints',json(?)) WHERE id=?",
                               (json.dumps([order] if order else []),thread))
                    db.execute("INSERT INTO mail_profile_enrichment(mailbox,thread_id,revision,attempt) VALUES (?,?,?,?)",
                               (archive.mailbox,thread,stored_mail.revision(view),stored_mail.PROFILE_MAX_ATTEMPTS))
            claimed=stored_mail.claim_profile(archive,prepare_orders=True)
            self.assertEqual(claimed[0],'order')
            with archive.connection() as db:
                rows=dict(db.execute("SELECT thread_id,attempt FROM mail_profile_enrichment"))
            self.assertEqual(rows,{'order':1,'no-order':stored_mail.PROFILE_MAX_ATTEMPTS,
                                   'old-order':stored_mail.PROFILE_MAX_ATTEMPTS})

    @patch.dict(os.environ,LINGXING_ORDER_QUEUE_ENABLED='false')
    def test_reliable_customer_sn_and_manual_product_channel_phone_stay(self):
        settings=replace(self.settings,lingxing_mcp_key='synthetic',
                         lingxing_mcp_url='https://example.test/mcp')
        source=type('TestOrderSource',(),{'query_profile_orders':AsyncMock(
            return_value={'status':'found','orders':[sanitize_multiplatform_order(order_response())],'coverage_complete':True})})()
        with patch.object(main,'_settings',settings), patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'), patch.object(customer_erp,'backend',return_value=source):
            client=login()
            archive=mail_sync.store()
            seed(archive,'case-manual',[message('current','Order '+ORDER+'. Serial Number: '+SERIAL+'. It does not start.')])
            self.assertTrue(stored_mail.process(archive,queue_chinese=False))
            with mailboxes.init().connection() as db:
                token=mailboxes.current.set(mailboxes.bind(mailboxes.load(db,'default')))
            try:
                asyncio.run(stored_mail.enrich_profile(archive))
            finally:
                mailboxes.current.reset(token)
            url='/review/threads/case-manual/customer-profile'
            data=client.get(url).json()
            self.assertEqual(data['erp']['orders'][0]['serial_numbers'], [])
            edit=client.put(url,json={'email':EMAIL,'confirmed':True,'revision':data['profile']['revision'],
                 'fields':{'channel':'Amazon','phone':'+1 234 555 0100','order_number':ORDER},'purchases':[],
                 'inquiry':{'revision':data['inquiry']['revision'],'models':['Shell S3']}})
            self.assertEqual(edit.status_code,200,edit.text)
            fresh=client.get(url).json()
            profile=fresh['profile']['product_summary']
            self.assertEqual(profile['channel'],'Amazon')
            self.assertEqual(profile['product'],'Shell S3')
            self.assertEqual(profile['phone'],'+1 234 555 0100')
            self.assertEqual(fresh['inquiry']['models'],['Shell S3'])
            self.assertEqual(source.query_profile_orders.await_count,1)
