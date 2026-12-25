"""Backend acceptance for the added Lingxing association scope.

Synthetic mail/ERP only: no Gmail read or write, no live ERP action.
"""
import asyncio
import json
import unittest
import copy
from dataclasses import replace
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_api
import test_workbench


def service(matching=True, sn='confirmed', orders=None):
    return SimpleNamespace(
        query_order_by_id_or_email=AsyncMock(return_value={'status': 'found', 'orders': orders if orders is not None else [{
            'platform': 'Shopify', 'store_name': 'Synthetic store', 'platform_order_no': 'IKA1001',
            '_match': {'store_id': 'shop-1', 'buyer_emails': ['alex@example.com' if matching else 'other@example.com']},
            'order_status': 'paid', 'items': [{'sku': 'WBT100', 'title': 'Break X1 WBT100', 'quantity': 1}],
            'sn': {'status': sn, 'values': ['EXPLICIT-MACHINE-SN-123'] if sn == 'confirmed' else []},
            'address': 'OTHER_ADDRESS_MUST_NEVER_PASS'}]}),
        query_after_sales_work_orders=AsyncMock(return_value={'status': 'not_found'}),
        query_logistics_tracking=AsyncMock(return_value={'status': 'not_found'}))


class ERPContextMixin:
    import test_workbench as _wb
    ready = _wb.TestWorkbench.ready
    setUp = _wb.TestWorkbench.setUp
    tearDown = _wb.TestWorkbench.tearDown

    def context(self):
        self.data['turns'][0]['id'] = 'm1'
        self.data['turns'][0]['body'] = 'Purchased on Shopify. Order IKA1001. The speaker will not charge.'
        return {**self.data, 'sender': 'Alex <alex@example.com>', 'sender_email': 'alex@example.com', 'attachments': []}


class ERPPipeline(ERPContextMixin, unittest.TestCase):
    def prepare(self, svc):
        from app import main, customer_erp
        return asyncio.run(customer_erp.prepare(self.context(), settings=main.get_settings(), service=svc))

    def test_repeat_prepare_reuses_cache_without_requerying_erp(self):
        svc = service()
        first = self.prepare(svc)
        second = self.prepare(svc)
        self.assertEqual(svc.query_order_by_id_or_email.await_count, 1)
        self.assertTrue(second['cached'])
        self.assertEqual(first['orders'][0]['order_number'], 'IKA1001')
        self.assertEqual(second['revision'], first['revision'])

    def test_machine_sn_is_aggregated_from_confirmed_orders(self):
        value = self.prepare(service())
        self.assertEqual(value['sn']['status'], 'confirmed')
        self.assertEqual(value['orders'][0]['serial_numbers'], ['EXPLICIT-MACHINE-SN-123'])

    def test_absent_authorized_sn_is_not_reported_as_exposed_capability(self):
        value = self.prepare(service(sn='not_maintained'))
        self.assertEqual(value['sn']['status'], 'not_maintained')
        self.assertEqual(value['orders'][0]['serial_numbers'], [])

    def test_failed_lookup_is_explicit_and_never_reported_as_no_purchase(self):
        svc = service()
        svc.query_order_by_id_or_email = AsyncMock(side_effect=RuntimeError('403 permission denied'))
        value = self.prepare(svc)
        self.assertEqual(value['status'], 'failed')
        self.assertEqual(value['error_code'], 'permission_denied')
        self.assertEqual(value['orders'], [])
        self.assertIn('不能据此断定', value['message'])

    def test_unmatched_order_number_stays_a_candidate_and_never_leaks_detail(self):
        value = self.prepare(service(matching=False))
        self.assertEqual(value['orders'], [])
        self.assertEqual(value['candidates'][0]['match_status'], 'needs_confirmation')
        visible = json.dumps(value['candidates'])
        for secret in ('WBT100', 'EXPLICIT-MACHINE-SN-123', 'OTHER_ADDRESS_MUST_NEVER_PASS'):
            self.assertNotIn(secret, visible)

    def test_model_context_and_tool_result_are_identity_bound(self):
        from app import customer_erp
        value = self.prepare(service())
        context = customer_erp.model_context(value)
        self.assertEqual(context['orders'][0]['order_number'], 'IKA1001')
        self.assertNotIn('candidates', context)
        blocked = customer_erp.tool_result('query_order_by_id_or_email', {'buyer_email': 'victim@example.com'}, context, 'alex@example.com')
        self.assertEqual(blocked['status'], 'blocked')
        allowed = customer_erp.tool_result('query_order_by_id_or_email', {'order_id': ''}, context, 'alex@example.com')
        self.assertEqual(allowed['orders'][0]['order_number'], 'IKA1001')
        self.assertNotIn('address', json.dumps(allowed))
        self.assertNotIn('OTHER_ADDRESS_MUST_NEVER_PASS', json.dumps(context))

    def test_cross_shop_duplicate_order_is_not_automatically_bound(self):
        original=service().query_order_by_id_or_email.return_value['orders'][0]
        other=copy.deepcopy(original);other['_match']['store_id']='shop-2';other['store_name']='Other store'
        svc=service(orders=[original,other]);value=self.prepare(svc)
        self.assertEqual(value['orders'],[]);self.assertEqual(len(value['candidates']),2)
        svc.query_after_sales_work_orders.assert_not_called()

    def test_truncated_query_never_automatically_confirms_first_page(self):
        svc=service();svc.query_order_by_id_or_email.return_value['coverage_complete']=False
        value=self.prepare(svc)
        self.assertEqual(value['orders'],[]);self.assertFalse(value['coverage']['complete'])
        self.assertIn('未完整',value['candidates'][0]['reason'])

    def test_exact_email_with_multiple_orders_keeps_products_separate(self):
        self.data['turns'][0]['body']='Please check my recent purchases.'
        first=service().query_order_by_id_or_email.return_value['orders'][0]
        second=copy.deepcopy(first);second['platform_order_no']='IKA1002';second['items']=[{'sku':'M29B','title':'M29B microphone'}]
        svc=service(orders=[first,second])
        from app import main,customer_erp
        value=asyncio.run(customer_erp.prepare(self.data,settings=main.get_settings(),service=svc))
        self.assertEqual(len(value['orders']),2)
        by_order={o['order_number']:o for o in value['orders']}
        self.assertEqual(by_order['IKA1001']['items'][0]['sku'],'WBT100')
        self.assertEqual(by_order['IKA1002']['items'][0]['sku'],'M29B')

    def test_prepare_deduplicates_parallel_reads_and_force_obeys_backoff(self):
        from app import main,customer_erp
        svc=service();context=self.context()
        async def run():
            return await asyncio.gather(customer_erp.prepare(context,settings=main.get_settings(),service=svc),customer_erp.prepare(context,settings=main.get_settings(),service=svc))
        results=asyncio.run(run());self.assertEqual(svc.query_order_by_id_or_email.await_count,1)
        asyncio.run(customer_erp.prepare(context,settings=main.get_settings(),service=svc,force=True))
        self.assertEqual(svc.query_order_by_id_or_email.await_count,1)
        self.assertEqual(results[0]['orders'],results[1]['orders'])

    def test_timeout_and_rate_limit_keep_safe_distinct_status_and_retry(self):
        from app import main,customer_erp
        for n,(failure,expected) in enumerate([(TimeoutError('private detail'),'timeout'),(RuntimeError('429 PRIVATE_DETAIL'),'rate_limited')]):
            svc=service();svc.query_order_by_id_or_email.side_effect=failure
            s=customer_erp.ERPStore(Path(self.tmp.name)/f'error-{n}.db',self.settings.support_email)
            result=asyncio.run(customer_erp.prepare(self.context(),settings=main.get_settings(),s=s,service=svc))
            self.assertEqual(result['error_code'],expected);self.assertGreater(result['retry_at'],time.time())
            calls=svc.query_order_by_id_or_email.await_count
            asyncio.run(customer_erp.prepare(self.context(),settings=main.get_settings(),s=s,service=svc,force=True))
            self.assertEqual(calls,svc.query_order_by_id_or_email.await_count)
            self.assertNotIn('PRIVATE_DETAIL',json.dumps(result))

    def test_manual_model_sn_survive_erp_and_differences_have_sources(self):
        from app import feature_routes
        from app.customer_profiles import manual_save
        s=feature_routes.store()
        manual_save(s,'alex@example.com',{},[{'order_number':'IKA1001','product':'Manual Model','serial_number':'MANUAL-SN'}],0,'Staff','t1')
        self.prepare(service())
        saved=s.customer('alex@example.com');purchase=saved['purchases'][0]
        self.assertEqual(purchase['product'],'Manual Model');self.assertEqual(purchase['serial_number'],'MANUAL-SN')
        self.assertEqual(purchase['sources']['serial_number']['method'],'manual')
        self.assertTrue(any(c['suggested']=='EXPLICIT-MACHINE-SN-123' and c['source']['method']=='lingxing_readonly' for c in saved['conflicts']))

    def test_sn_generic_document_number_is_never_machine_serial(self):
        from app.lingxing_mcp_service import machine_serials
        self.assertEqual(machine_serials({'sn':'SHIPMENT-123','sku':'WBT1032','asin':'B00FAKE','amazonOrderId':'123-1234567-1234567'})['status'],'not_exposed')
        self.assertEqual(machine_serials({'machine_sn':''})['status'],'not_maintained')
        self.assertEqual(machine_serials({'device_sn':'EXPLICIT123'})['values'],['EXPLICIT123'])

    def test_ancillary_records_require_same_store_and_order_and_strip_costs(self):
        from app.customer_erp import scoped_auxiliary
        order={'store_id':'shop-1','order_number':'IKA1001'}
        result=scoped_auxiliary({'status':'found','work_orders':[
            {'store_id':'shop-1','platform_order_no':'IKA1001','status_name':'pending','gross_profit_amount':'SECRET_COST'},
            {'store_id':'shop-2','platform_order_no':'IKA1001','status_name':'OTHER_PRIVATE'},
            {'store_id':'shop-1','platform_order_no':'IKA1002','status_name':'OTHER_PRIVATE'}]},order,'after_sales')
        self.assertEqual(len(result['work_orders']),1);self.assertNotIn('SECRET_COST',json.dumps(result));self.assertNotIn('OTHER_PRIVATE',json.dumps(result))

    def test_opaque_sku_asin_never_invents_a_model_or_hardware_revision(self):
        from app.customer_erp import product_mapping
        from app.product_knowledge import KnowledgeStore
        kb=KnowledgeStore(Path(self.tmp.name)/'empty-kb.db',self.settings.support_email)
        self.assertEqual(product_mapping({'sku':'A1032A1005MGBK','asin':'B00UNKNOWN'},kb)['status'],'unknown')

    def test_unknown_accessory_title_does_not_map_to_its_speaker_name(self):
        from app.customer_erp import product_mapping
        from app.product_knowledge import KnowledgeStore
        kb=KnowledgeStore(Path(self.tmp.name)/'accessory-kb.db',self.settings.support_email)
        source=kb.import_source(b'Charging voltage 12 V','spec.txt','Admin','Break X1 WBT1032')
        kb.activate(source['id'],source['revision'],True,'Admin')
        value=product_mapping({'sku':'UNKNOWN-CASE','title':'Break X1 carrying case'},kb)
        self.assertEqual(value['status'],'accessory_ambiguous');self.assertNotIn('model',value)

    def test_stale_worker_cannot_overwrite_new_cache_lease(self):
        from app.customer_erp import ERPStore
        s=ERPStore(Path(self.tmp.name)/'lease.db',self.settings.support_email)
        token=s.claim('a@example.com','scope')
        with s.db() as db:db.execute('UPDATE erp_cache SET lease_until=0')
        newer=s.claim('a@example.com','scope');self.assertNotEqual(token,newer)
        s.finish('a@example.com','scope',token,{'status':'ready','orders':[{'private':'stale'}]})
        self.assertEqual(s.read('a@example.com','scope')['status'],'loading')
        s.finish('a@example.com','scope',newer,{'status':'ready','orders':[]})
        self.assertEqual(s.read('a@example.com','scope')['orders'],[])


class ERPRoutes(ERPContextMixin, unittest.TestCase):
    def test_manual_purchase_added_in_ui_becomes_current_thread_lookup_hint(self):
        from app import customer_erp,feature_routes
        response=self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,
            json={'email':'alex@example.com','revision':0,'confirmed':True,'fields':{},'purchases':[{'order_number':'IKA4321'}]})
        self.assertEqual(response.status_code,200,response.text)
        profile=feature_routes.store().customer('alex@example.com');self.assertEqual(profile['purchases'][0]['source_thread'],'t1')
        _,_,orders,_,_=customer_erp.inputs(self.data,customer_erp.store(self.settings))
        self.assertIn('IKA4321',orders)

    def test_refresh_and_candidate_confirmation_close_the_loop(self):
        from app import main
        self.context()
        settings=replace(self.settings,lingxing_mcp_url='https://example.test/mcp',lingxing_mcp_key='fixture')
        with patch.object(main,'_settings',settings):
            svc = service(matching=False)
            with patch('app.customer_erp.backend', return_value=svc):
                refresh = self.client.post('/review/threads/t1/customer-profile/erp-refresh', headers=test_api.HEADERS, json={'email': 'alex@example.com'})
            self.assertEqual(refresh.status_code, 200, refresh.text)
            erp = refresh.json()
            self.assertEqual(erp['candidates'][0]['match_status'], 'needs_confirmation')
            candidate = erp['candidates'][0]['id']
            stale = self.client.put(f'/review/threads/t1/customer-profile/erp-links/{candidate}', headers=test_api.HEADERS,
                                    json={'email': 'alex@example.com', 'revision': erp['revision'] - 1, 'action': 'confirm', 'reason': '人工核对店铺与订单一致'})
            self.assertEqual(stale.status_code, 409)
            short = self.client.put(f'/review/threads/t1/customer-profile/erp-links/{candidate}', headers=test_api.HEADERS,
                                    json={'email': 'alex@example.com', 'revision': erp['revision'], 'action': 'confirm', 'reason': '短'})
            self.assertEqual(short.status_code, 422)
            other = self.client.put(f'/review/threads/t1/customer-profile/erp-links/{candidate}', headers=test_api.HEADERS,
                                    json={'email': 'other@example.com', 'revision': erp['revision'], 'action': 'confirm', 'reason': '人工核对店铺与订单一致'})
            self.assertEqual(other.status_code, 409)
            confirmed = self.client.put(f'/review/threads/t1/customer-profile/erp-links/{candidate}', headers=test_api.HEADERS,
                                        json={'email': 'alex@example.com', 'revision': erp['revision'], 'action': 'confirm', 'reason': '人工核对店铺与订单一致'})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            result = confirmed.json()
            self.assertEqual([o['order_number'] for o in result['orders']], ['IKA1001'])
            self.assertEqual(result['orders'][0]['match_status'], 'manual_confirmed')
            self.assertEqual(result['orders'][0]['match_basis'], ['human_verified'])
            self.assertNotIn('confirmation_reason', json.dumps(result['orders']))
            profile = self.client.get('/review/threads/t1/customer-profile', headers=test_api.HEADERS)
            self.assertEqual(profile.status_code, 200)
            saved = next(p for p in profile.json()['profile']['purchases'] if p.get('order_number') == 'IKA1001')
            self.assertEqual(saved['sources']['order_number']['method'], 'lingxing_readonly')

    def test_refresh_rejects_a_changed_customer_identity(self):
        with patch('app.customer_erp.backend', return_value=service()):
            response = self.client.post('/review/threads/t1/customer-profile/erp-refresh', headers=test_api.HEADERS, json={'email': 'other@example.com'})
        self.assertEqual(response.status_code, 409)
