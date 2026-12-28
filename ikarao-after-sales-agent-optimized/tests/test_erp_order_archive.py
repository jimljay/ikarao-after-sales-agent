"""Durable ERP storage using synthetic data and the normal background/API paths."""
import asyncio
from dataclasses import replace
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, patch

from app import customer_erp, mail_sync, mailboxes, main, stored_mail
from app.erp_order_archive import OrderArchive
from app.lingxing_mcp_service import ERPQueryError, LingxingMCPService, sanitize_multiplatform_order
from test_erp_compact_profile import EMAIL, ORDER, order_response
from test_stored_mail import login, message, seed
import test_workbench


class ExactSource:
    def __init__(self, result):
        self.requests = AsyncMock(return_value=result)
        self.query_order_by_id_or_email = AsyncMock(side_effect=AssertionError('Unexpected mailbox-wide fallback.'))

    async def query_profile_orders(self, order_id):
        return await self.requests(order_id=order_id)


def exact(**kwargs):
    return {'status':'found','coverage_complete':True,'orders':[sanitize_multiplatform_order(order_response(**kwargs))]}


class DurableERP(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    def settings_for_orders(self):
        return replace(self.settings,lingxing_mcp_url='https://example.test/mcp',lingxing_mcp_key='fixture')

    def view(self, tid='one', order=ORDER, extra=''):
        return {'thread_id':tid,'turns':[message('one','Order '+order+'. My speaker has stopped working. '+extra)]}

    def prepare(self, view, settings, source, force=False):
        return asyncio.run(customer_erp.prepare(view,settings,service=source,force=force))

    def test_saved_order_survives_reopening_database_and_is_reused_across_threads_and_aliases(self):
        settings=self.settings_for_orders()
        source=ExactSource(exact())
        value=self.prepare(self.view(),settings,source)
        self.assertEqual(value['status'],'ready')
        first=OrderArchive(customer_erp.store(settings),EMAIL).read(ORDER)
        self.assertEqual(first['model'],'Break X1')
        self.assertEqual(first['items'][0]['sku'],'test-speaker')
        self.assertNotIn('NEVER_IN_COMPACT_DATA',json.dumps(first))
        self.assertNotIn('TEST_AMOUNT',json.dumps(first))

        # Different thread + order-hint scope, but the same explicit named/numbered order.
        self.prepare(self.view('two',extra='Previously mentioned order IKA89999.'),settings,source)
        self.assertEqual([call.kwargs['order_id'] for call in source.requests.await_args_list],
                         [ORDER,'IKA89999'])
        second=OrderArchive(customer_erp.store(settings),EMAIL).read('5500000000123')
        self.assertEqual(first,second)
        with customer_erp.store(settings).db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM erp_order_archive").fetchone()[0],1)

    def test_429_makes_one_request_preserves_result_and_timestamp_and_applies_shared_backoff(self):
        settings=self.settings_for_orders()
        source=ExactSource(exact())
        self.prepare(self.view(),settings,source)
        store=customer_erp.store(settings)
        saved=OrderArchive(store,EMAIL).read(ORDER)
        with store.db() as db:
            db.execute('UPDATE erp_cache SET retry_at=0')
        source.requests.side_effect=ERPQueryError('rate_limited')
        source.requests.reset_mock()
        value=self.prepare(self.view('limited',extra='Order IKA89999 also exists.'),settings,source,force=True)
        self.assertEqual(value['error_code'],'rate_limited')
        source.requests.assert_awaited_once()
        source.query_order_by_id_or_email.assert_not_awaited()
        self.assertEqual(OrderArchive(customer_erp.store(settings),EMAIL).read(ORDER),saved)
        with store.db() as db:
            before=db.execute('SELECT retry_at FROM erp_order_backoff').fetchone()[0]
        source.requests.reset_mock()
        self.prepare(self.view('same-issuer','IKA87531'),settings,source,force=True)
        source.requests.assert_not_awaited()
        with store.db() as db:
            self.assertEqual(db.execute('SELECT retry_at FROM erp_order_backoff').fetchone()[0],before)

    def test_empty_incomplete_and_new_store_are_distinct_and_no_rows_are_deleted(self):
        settings=self.settings_for_orders()
        source=ExactSource(exact())
        view=self.view()
        self.prepare(view,settings,source)
        store=customer_erp.store(settings)
        archive=OrderArchive(store,EMAIL)
        self.assertIsNotNone(archive.read(ORDER))
        def refresh(result):
            with store.db() as db:
                db.execute('UPDATE erp_cache SET retry_at=0')
            source.requests.return_value=result
            self.prepare(view,settings,source,force=True)
        refresh({'status':'not_found','coverage_complete':False})
        self.assertIsNotNone(archive.read(ORDER))
        refresh({'status':'not_found','coverage_complete':True})
        self.assertIsNone(archive.read(ORDER))
        self.assertIsNone(archive.read('5500000000123'))
        refresh(exact(shop='other-shop'))
        self.assertIsNotNone(archive.read(ORDER))
        self.assertIsNone(archive.read('5500000000123'))
        with store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_order_archive').fetchone()[0],2)
        self.assertIsNone(OrderArchive(store,'another-buyer@example.test').read(ORDER))
        for updated in [replace(settings,lingxing_mcp_key='replaced'),
                        replace(settings,gmail_refresh_token='new-binding')]:
            self.assertIsNone(OrderArchive(customer_erp.store(updated),EMAIL).read(ORDER))

    def test_changed_order_facts_are_retained_and_identical_checks_do_not_copy(self):
        settings=self.settings_for_orders()
        svc=ExactSource(exact())
        view=self.view()
        self.prepare(view,settings,svc)
        store=customer_erp.store(settings)
        for quantity in (2,2):
            with store.db() as db:
                db.execute('UPDATE erp_cache SET retry_at=0')
            svc.requests.return_value=exact(quantity=quantity)
            self.prepare(view,settings,svc,force=True)
        with store.db() as db:
            prior=[json.loads(row[0]) for row in db.execute('SELECT facts FROM erp_order_versions')]
        self.assertEqual([record['items'][0]['quantity'] for record in prior],[1])
        self.assertEqual(OrderArchive(store,EMAIL).read(ORDER)['items'][0]['quantity'],2)

    def test_downgraded_permission_hides_previously_verified_rows_until_each_is_revalidated(self):
        settings=self.settings_for_orders()
        source=ExactSource(exact())
        self.prepare(self.view(),settings,source)
        store=customer_erp.store(settings)
        archive=OrderArchive(store,EMAIL)
        self.assertIsNotNone(archive.read(ORDER))
        with store.db() as db:
            db.execute('UPDATE erp_cache SET retry_at=0')
        source.requests.side_effect=ERPQueryError('permission_denied')
        self.prepare(self.view(),settings,source,force=True)
        self.assertIsNone(archive.read(ORDER))
        with store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_order_archive').fetchone()[0],1)
            db.execute('UPDATE erp_order_backoff SET retry_at=0')
        source.requests.side_effect=None
        source.requests.return_value={'status':'not_found','coverage_complete':True}
        self.prepare(self.view('other','IKA81234'),settings,source)
        self.assertIsNone(archive.read(ORDER))
        source.requests.return_value=exact()
        self.prepare(self.view(),settings,source)
        # The short-lived per-thread cache can defer work until its existing retry boundary.
        with store.db() as db:
            db.execute('UPDATE erp_cache SET retry_at=0')
        self.prepare(self.view(),settings,source,force=True)
        self.assertIsNotNone(archive.read(ORDER))

    def test_historical_open_uses_durable_result_and_preserves_staff_values(self):
        settings=self.settings_for_orders()
        source=ExactSource(exact())
        with patch.object(main,'_settings',settings),patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'):
            archive=mail_sync.store()
            historic=seed(archive,'historical',[message('old','Order '+ORDER+'. My speaker has stopped working.',age=65)],
                           state='replied')
            from app.customer_inquiry import ensure
            from app.feature_routes import store as profile_store
            ensure(profile_store(),historic,EMAIL)
            self.assertTrue(stored_mail.process(archive,queue_chinese=False))
            self.prepare(self.view('another'),settings,source)
            client=login()
            url='/review/threads/historical/customer-profile'
            with patch('app.customer_erp.prepare',side_effect=AssertionError('Mail open must be read-only.')):
                profile=client.get(url).json()
                compact=profile['profile']['product_summary']
                self.assertEqual(compact['channel'],'Shopify')
                self.assertEqual(compact['product'],'Break X1')
                self.assertGreater(profile['profile']['product_summary_sources']['channel']['date'],0)
                result=client.put(url,json={'email':EMAIL,'confirmed':True,'revision':profile['profile']['revision'],
                    'inquiry_revision':profile['inquiry']['revision'],'purchases':[],
                    'fields':{'channel':'Walmart','phone':'+1 234 555 0100'}})
                self.assertEqual(result.status_code,200,result.text)
                compact=client.get(url).json()['profile']['product_summary']
                self.assertEqual(compact['channel'],'Walmart')
                self.assertEqual(compact['phone'],'+1 234 555 0100')
            source.requests.assert_awaited_once()

    def test_current_profile_reuses_orders_and_preserves_details_during_429(self):
        from app.customer_inquiry import ensure
        from app.feature_routes import store as feature_store

        settings = self.settings_for_orders()
        source = ExactSource(exact())
        with patch.object(main,'_settings',settings), patch.dict(os.environ, MAIL_STORED_TEXT_ENABLED='true'):
            archive = mail_sync.store()
            view = seed(archive, 'historic', [message('msg', f'Order {ORDER}. The speaker will not start.', age=60)])
            ensure(feature_store(), view, EMAIL)
            self.assertTrue(stored_mail.process(archive,queue_chinese=False))
            client=login()
            url='/review/threads/historic/customer-profile'
            asyncio.run(customer_erp.prepare(view, settings, service=source))
            self.assertEqual(len(client.get(url).json()['erp']['orders']),1)

            store=customer_erp.store(settings)
            with store.db() as db:
                db.execute('UPDATE erp_cache SET expires=0,retry_at=0')
            asyncio.run(customer_erp.prepare(view, settings, service=source))
            source.requests.assert_awaited_once()
            self.assertEqual(len(client.get(url).json()['erp']['orders']),1)

            with store.db() as db:
                db.execute('UPDATE erp_cache SET expires=0,retry_at=0')
            source.requests.side_effect=ERPQueryError('rate_limited')
            result=asyncio.run(customer_erp.prepare(view,settings,service=source,force=True))
            self.assertEqual(result['error_code'],'rate_limited')
            current=client.get(url).json()
            self.assertEqual(len(current['erp']['orders']),1)
            self.assertEqual(current['profile']['product_summary']['channel'],'Shopify')

            with store.db() as db:
                db.execute('UPDATE erp_cache SET expires=0,retry_at=0')
                db.execute('UPDATE erp_order_backoff SET retry_at=0')
            source.requests.side_effect=ERPQueryError('permission_denied')
            asyncio.run(customer_erp.prepare(view,settings,service=source,force=True))
            revoked=client.get(url).json()
            self.assertEqual(revoked['erp']['orders'],[])
            self.assertEqual(revoked['profile']['product_summary'],{'order_number':ORDER})
            for row in revoked['profile']['purchases']:
                self.assertFalse(row.get('erp_link_id'))
                self.assertFalse(row.get('store_id'))
            with store.db() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM erp_order_archive').fetchone()[0],1)
            self.assertTrue(any(row.get('erp_link_id') for row in feature_store().customer(EMAIL)['purchases']))
            put=client.put(url,json={'email':EMAIL,'confirmed':True,'revision':revoked['profile']['revision'],
                                     'purchases':[],'fields':{'phone':'8885550100'}})
            self.assertEqual(put.status_code,200,put.text)
            self.assertTrue(any(row.get('erp_link_id') for row in feature_store().customer(EMAIL)['purchases']))
            self.assertEqual(feature_store().customer(EMAIL)['fields']['phone'],'8885550100')

    def test_missing_auth_never_calls_lingxing(self):
        settings = replace(self.settings_for_orders(), lingxing_mcp_key='')
        view=self.view()
        with patch.object(main,'_settings',settings), patch.dict(os.environ, MAIL_STORED_TEXT_ENABLED='true'), \
             patch('app.lingxing_mcp_service.LingxingMCPService._call_readonly_action',new_callable=AsyncMock) as call:
            outcome=asyncio.run(customer_erp.prepare(view,settings,force=True))
            call.assert_not_awaited()
            self.assertEqual(outcome['status'],'not_configured')


    def test_complete_two_store_conflict_invalidates_another_scopes_confirmed_rows(self):
        from app.agent_runner import _cached_order_evidence

        settings=self.settings_for_orders()
        source=ExactSource(exact())
        original=self.view()
        self.prepare(original,settings,source)
        self.assertEqual(len(asyncio.run(customer_erp.current(original,settings))['orders']),1)
        self.assertEqual(len(_cached_order_evidence(original,settings)['orders']),1)
        source.requests.return_value={'status':'found','coverage_complete':True,
            'orders':[sanitize_multiplatform_order(order_response(shop=shop)) for shop in ('first','second')]}
        other=self.view('two',extra='Order IKA89999 was also mentioned.')
        self.prepare(other,settings,source,force=True)
        self.assertIsNone(OrderArchive(customer_erp.store(settings),EMAIL).read(ORDER))
        self.assertEqual(asyncio.run(customer_erp.current(original,settings))['orders'],[])
        self.assertEqual(_cached_order_evidence(original,settings)['orders'],[])

    def test_removing_purchase_keeps_it_out_of_summary_and_draft(self):
        from app.agent_runner import _cached_order_evidence
        from app.customer_inquiry import ensure
        from app.feature_routes import store as feature_store

        settings=self.settings_for_orders()
        with patch.object(main,'_settings',settings),patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'):
            archive=mail_sync.store()
            view=seed(archive,'removed',[message('same',f'Order {ORDER}. The speaker will not start.',age=60)])
            ensure(feature_store(),view,EMAIL)
            self.assertTrue(stored_mail.process(archive,queue_chinese=False))
            self.prepare(view,settings,ExactSource(exact()))
            client=login()
            url='/review/threads/removed/customer-profile'
            initial=client.get(url).json()
            self.assertEqual(initial['profile']['product_summary']['channel'],'Shopify')
            result=client.put(url,json={'email':EMAIL,'confirmed':True,'revision':initial['profile']['revision'],
                                        'purchases':[],'fields':{'phone':'8885550100'}})
            self.assertEqual(result.status_code,200,result.text)
            current=client.get(url).json()
            self.assertEqual(current['erp']['orders'],[])
            self.assertNotIn('channel',current['profile']['product_summary'])
            self.assertNotIn('product',current['profile']['product_summary'])
            self.assertEqual(_cached_order_evidence(view,settings)['orders'],[])
            self.assertIsNotNone(OrderArchive(customer_erp.store(settings),EMAIL).read(ORDER))

    @patch.dict(os.environ,LINGXING_ORDER_QUEUE_ENABLED='false')
    def test_background_attempt_waits_for_account_backoff(self):
        settings=self.settings_for_orders()
        source=ExactSource(exact())
        source.requests.side_effect=ERPQueryError('rate_limited')
        with patch.object(main,'_settings',settings),patch.dict(os.environ,MAIL_STORED_TEXT_ENABLED='true'),patch.object(customer_erp,'backend',return_value=source):
            mirror=mail_sync.store()
            seed(mirror,'pending',[message('m','Order '+ORDER+'. The speaker stopped working.')])
            self.assertTrue(stored_mail.process(mirror,queue_chinese=False))
            with mailboxes.init().connection() as db:
                binding=mailboxes.bind(mailboxes.load(db,'default'))
            token=mailboxes.current.set(binding)
            try:
                asyncio.run(stored_mail.enrich_profile(mirror))
                cutoff=OrderArchive(customer_erp.store(settings),EMAIL).retry_at()
                with mirror.connection() as db:
                    task=db.execute("SELECT attempt,due FROM mail_profile_enrichment WHERE thread_id='pending'").fetchone()
                source.requests.assert_awaited_once()
                self.assertEqual(task[0],1)
                self.assertGreaterEqual(task[1],cutoff)
                self.assertGreater(cutoff,time.time())
            finally:
                mailboxes.current.reset(token)

    def test_mcp_rate_limit_stops_the_second_selector(self):
        source=LingxingMCPService(None)
        source._call_readonly_action=AsyncMock(return_value={'ok':False,'error_code':'rate_limited'})
        with self.assertRaises(ERPQueryError):
            asyncio.run(source.query_profile_orders(ORDER))
        source._call_readonly_action.assert_awaited_once()
