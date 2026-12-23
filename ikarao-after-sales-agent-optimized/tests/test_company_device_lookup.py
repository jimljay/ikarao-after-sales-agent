"""Mock-only company backend and synthetic mailbox tests."""
import asyncio
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_api
import test_workbench
from app import company_device_lookup as devices, customer_inquiry, document_reading as docs, feature_routes, mail_sync
from app import customer_profiles, image_evidence, inquiry_resolution, shipment_channel
import test_photo_serial

SERIAL='BKX1f14820573619'
SECOND='BKX1z24930684720'
CONFIG={'environment':'test','url':'https://admin-api-test.ikarao.com/sysDevice/list','mailbox_ids':['default']}


def page(rows,total=None):
    return {'data':{'records':rows,'total':len(rows) if total is None else total}}


class DeviceLookup(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready
    fixture=test_photo_serial.SerialPhoto.fixture
    profile=test_photo_serial.SerialPhoto.profile

    def configure(self, fn):
        env=patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(CONFIG),COMPANY_SN_LOOKUP_TOKEN='synthetic-only')
        env.start();self.addCleanup(env.stop)
        transport=httpx.MockTransport(fn)
        original=devices.fetch
        mocked=patch.object(devices,'activation_provider',side_effect=lambda cfg,sn:original(cfg,sn,transport=transport))
        fetch=mocked.start();self.addCleanup(mocked.stop)
        return fetch

    def save(self, profile, value):
        return self.client.put('/review/threads/t1/customer-profile',headers=test_api.HEADERS,json={
            'email':profile['email'],'fields':{'serial_number':value},'purchases':[],
            'revision':profile['profile']['revision'],'inquiry_revision':profile['inquiry']['revision'],'confirmed':True})

    def test_open_reopen_correct_and_clear_serial_use_scoped_projection_only(self):
        def server(request):
            self.assertEqual(request.method,'POST')
            self.assertEqual(str(request.url),CONFIG['url'])
            self.assertEqual(request.headers['Authorization'],'synthetic-only')
            body=json.loads(request.content)
            serial=body['sn']
            self.assertEqual(body,dict(sn=serial,current=1,size=2,email='',countryFilter='',model='',actStartDate='',actEndDate=''))
            return httpx.Response(200,json=page([{'sn':serial,
                'actAt':'2026-02-02 07:04:37' if serial==SERIAL else '2026-01-10',
                'updateTime':'2026-12-03','region_code':'US-CA','address':'Never disclose street','customer':'PRIVATE-NAME'}]))
        fetch=self.configure(server)
        self.fixture(text='My Break X1 will not turn on. Serial Number: '+SERIAL)
        first=self.profile()
        self.assertEqual(first['activation']['first_activated_at'],'2026-02-02 07:04:37')
        self.assertNotIn('Never disclose street',json.dumps(first));self.assertNotIn('PRIVATE-NAME',json.dumps(first))
        self.assertEqual(set(first['activation']),{'status','first_activated_at','environment','serial_number','message_id'})
        self.assertNotIn('US-CA',json.dumps(first))
        self.assertNotIn('2026-12-03',json.dumps(first))
        with feature_routes.store().db() as db:
            projected=json.loads(db.execute('SELECT payload FROM company_serial_cache').fetchone()[0])
            self.assertEqual(set(projected),{'status','first_activated_at'})
        self.assertNotIn('2026-02-02',json.dumps(first['profile']))
        again=self.client.get('/review/threads/t1/activation',headers=test_api.HEADERS)
        self.assertEqual(again.json(),first['activation'])
        fetch.assert_called_once()
        edited=self.save(first,SECOND)
        self.assertEqual(edited.status_code,200,edited.text)
        self.assertEqual(edited.json()['activation']['first_activated_at'],'2026-01-10')
        current=self.profile()
        self.assertEqual(current['profile']['product_summary']['serial_number'],SECOND)
        self.assertEqual(self.save(current,'').json()['activation']['reason'],'no_confirmed_serial')
        self.assertEqual(self.profile()['activation']['status'],'unavailable')
        self.assertEqual(fetch.call_count,2)
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_late_result_and_duplicate_requests_cannot_replace_manual_change(self):
        entered,release=threading.Event(),threading.Event()
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        before=self.profile()
        def server(request):
            if json.loads(request.content)['sn']==SERIAL:
                entered.set();self.assertTrue(release.wait(6))
            return httpx.Response(200,json=page([{'sn':json.loads(request.content)['sn'],'actAt':'2026-01-01'}]))
        fetch=self.configure(server)
        with ThreadPoolExecutor(max_workers=2) as pool:
            in_flight=pool.submit(self.profile)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.profile()['activation']['status'],'pending')
                updated=self.save(before,SECOND)
                self.assertEqual(updated.json()['activation']['status'],'found')
            finally:release.set()
            self.assertEqual(in_flight.result()['activation']['reason'],'changed')
        self.assertEqual(fetch.call_count,2)

    def profile_during_shipment(self, during_lookup):
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        def shipment(store,view,email):
            # Ignore ensure calls from ingestion and resolution before the lookup.
            ensure.reset_mock()
            return during_lookup(store,view,email)
        with patch.object(devices,'lookup',return_value=devices.result('not_found')), \
                patch.object(shipment_channel,'lookup',side_effect=shipment), \
                patch.object(customer_inquiry,'ensure',wraps=customer_inquiry.ensure) as ensure, \
                patch.object(customer_inquiry,'product_summary',wraps=customer_inquiry.product_summary) as summary:
            result=self.profile()
        ensure.assert_called_once()
        self.assertEqual(summary.call_count,2)
        before,after=summary.call_args_list
        self.assertEqual(before.args[3]['product_summary']['serial_number'],SERIAL)
        self.assertIs(after.args[0],ensure.call_args.args[1])
        self.assertEqual(after.args[2],result['inquiry'])
        self.assertEqual(result['activation']['status'],'not_found')
        return result,before.args[3]['revision']

    def test_shipment_changed_alone_refreshes_view_and_rebuilds_summary(self):
        def refresh_mirror(store,view,email):
            self.data['turns'][0]['body']='My Break X1. Serial Number: '+SECOND
            mail_sync.store().save(self.data,{'reply_state':'pending','customer':email},[])
            return shipment_channel.result('unavailable','changed')

        result,revision=self.profile_during_shipment(refresh_mirror)
        self.assertEqual(result['shipment_channel']['reason'],'changed')
        profile=result['profile']
        self.assertEqual(profile['revision'],revision)
        self.assertEqual(profile['product_summary']['serial_number'],SECOND)
        self.assertEqual(profile['product_summary_sources']['serial_number']['value'],SECOND)
        self.assertNotIn('serial_number',profile['ambiguous_fields'])

    def test_profile_revision_change_alone_rebuilds_inquiry_and_summary(self):
        def manual_clear(store,view,email):
            inquiry=customer_inquiry.read(store,view['thread_id'],email)
            customer_profiles.manual_save(store,email,{'serial_number':''},[],store.customer(email)['revision'],
                                          'operator',view['thread_id'],inquiry_revision=inquiry['revision'])
            return shipment_channel.result('not_found')

        result,revision=self.profile_during_shipment(manual_clear)
        self.assertEqual(result['shipment_channel']['status'],'not_found')
        self.assertIs(result['inquiry']['sn_manual'],True)
        profile=result['profile']
        self.assertGreater(profile['revision'],revision)
        self.assertNotIn('serial_number',profile['product_summary'])
        self.assertNotIn('serial_number',profile['product_summary_sources'])
        self.assertNotIn('serial_number',profile['ambiguous_fields'])

    def test_same_model_manual_serial_requires_consistent_evidence_on_followup(self):
        models=['Break X1']
        for mid,number,conflict,expected,method in (
                ('old',SECOND,False,SECOND,'customer_mail'),
                ('old','',True,None,None),
                ('old',SERIAL.upper(),False,SERIAL,'manual'),
                ('old','BKX1',False,SERIAL,'manual'),
                ('old','',False,SERIAL,'manual'),
                ('new',SECOND,True,SERIAL,'manual')):
            with self.subTest(mid=mid,number=number,conflict=conflict):
                source=dict(method='manual',thread_id='t1',message_id=mid,inquiry_models=models)
                profile={'fields':{'serial_number':SERIAL},'sources':{'serial_number':source}}
                inquiry=dict(models=models,latest_message_id='new',sn_conflict=conflict)
                body='My Break X1.'+(' Serial Number: '+number if number else '')
                self.data['turns'][0].update(id='new',body=body)
                summary,ambiguous,sources=customer_inquiry.product_summary(
                    self.data,'alex@example.com',inquiry,profile,feature_routes.store().mailbox,True)
                self.assertEqual(summary.get('serial_number'),expected)
                self.assertEqual(sources.get('serial_number',{}).get('method'),method)
                self.assertEqual('serial_number' in ambiguous,expected is None)

    def test_inherited_serial_subject_on_third_turn_respects_device_swap(self):
        store=feature_routes.store()
        email='alex@example.com'
        first={**self.data['turns'][0],'id':'m1','subject':'SN: '+SERIAL,'body':'It will not charge.'}
        reply={**first,'subject':'Re: '+first['subject']}
        for swap in (False,True):
            with self.subTest(swap=swap):
                view={'thread_id':'swap' if swap else 'same','turns':[first]}
                initial=customer_inquiry.ensure(store,view,email)
                self.assertEqual(initial['sn_hints'][0]['method'],'customer_subject')
                view['turns'].append({**reply,'id':'m2','body':'换个设备，还是 Break X1。' if swap else 'My Break X1.'})
                customer_inquiry.ensure(store,view,email)
                view['turns'].append({**reply,'id':'m3','body':'Any news?'})
                inquiry=customer_inquiry.ensure(store,view,email)
                self.assertEqual(inquiry['latest_message_id'],'m3')
                summary,ambiguous,sources=customer_inquiry.product_summary(
                    view,email,inquiry,store.customer(email),store.mailbox,True)
                self.assertNotIn('serial_number',ambiguous)
                if swap:
                    self.assertEqual(inquiry['sn_hints'],[])
                    self.assertNotIn('serial_number',summary)
                    self.assertNotIn('serial_number',sources)
                else:
                    self.assertEqual(inquiry['sn_hints'][0]['method'],'customer_subject')
                    self.assertEqual(summary['serial_number'],SERIAL)
                    self.assertEqual(sources['serial_number']['message_id'],'m3')

    def test_third_turn_reply_after_swap_only_uses_new_subject_serial(self):
        self._check_swap_replies([
            (SERIAL,'这是另一台 Break X1',SERIAL,None),
            (SERIAL,'这是另一台 Break X1',SECOND,SECOND),
        ])

    def test_swap_turn_serial_is_not_pre_swap_evidence(self):
        swap='这是另一台 Break X1。'
        self._check_swap_replies([
            (SERIAL,swap+'SN: '+SECOND,SECOND,SECOND),
            (SECOND,swap,SECOND,SECOND),
            (SERIAL,swap,SERIAL,None),
        ])

        # With no earlier turn, only the swap title can be a carried-over title.
        mailbox=feature_routes.store().mailbox
        email='alex@example.com'
        for serial,expected in ((SERIAL,''),(SECOND,'Re: SN: '+SECOND)):
            with self.subTest(first_turn_swap=True,serial=serial):
                turns=[dict(id='m1',sender=email,subject='SN: '+SERIAL,body=swap+'SN: '+SECOND),
                       dict(id='m2',sender=email,subject='Re: SN: '+serial,body='Any news?')]
                self.assertEqual(customer_inquiry.serial_subject(
                    {'turns':turns},turns[-1],mailbox,email,turns=turns),expected)

    def _check_swap_replies(self,cases):
        store=feature_routes.store()
        email='alex@example.com'
        settings=SimpleNamespace(llm_api_key='mock',llm_provider='mock',llm_model='mock')

        async def cite_latest(*,user_prompt,**kwargs):
            facts=json.loads(user_prompt)['facts']
            return SimpleNamespace(raw_text=json.dumps({
                'models':[{'name':'Break X1','message_id':'m2'}],
                'fact_ids':[key for key,(mid,field,_) in facts.items() if mid=='m3' and field=='serial_number'],
                'issue':'Charging','reason':'The customer switched to the Break X1 in m2.'}))

        for swap_serial,body,serial,expected in cases:
            with self.subTest(swap_serial=swap_serial,body=body,serial=serial):
                subject='Re: SN: '+serial
                turns=[dict(id='m1',sender=email,subject='SN: '+SERIAL,body='It will not charge.'),
                       dict(id='m2',sender=email,subject='Re: SN: '+swap_serial,body=body),
                       dict(id='m3',sender=email,subject=subject,body='Any news?')]
                view={'thread_id':'swap-'+swap_serial+'-'+serial,'turns':turns}
                self.assertEqual(customer_inquiry.serial_subject(
                    view,turns[-1],store.mailbox,email,turns=turns),subject if expected else '')
                inquiry=customer_inquiry.ensure(store,view,email)
                self.assertEqual([h['method'] for h in inquiry['sn_hints']],['customer_subject'] if expected else [])
                summary,_=customer_inquiry.product_summary(view,email,inquiry,store.customer(email),store.mailbox)
                self.assertEqual(summary.get('serial_number'),expected)
                resolved=asyncio.run(inquiry_resolution.resolve(
                    store,view,email,settings,SimpleNamespace(generate_with_tools=cite_latest)))
                self.assertEqual(resolved['resolution_status'],'resolved')
                self.assertEqual(resolved['relevant_facts'],[['m3','serial_number',expected]] if expected else [])

    def test_reply_subject_after_correction_compares_titles_and_complete_body_serials(self):
        mailbox=feature_routes.store().mailbox
        email='alex@example.com'
        turns=[dict(id='m1',sender=email,subject='Charging',body='SN: '+SERIAL),
               dict(id='m2',sender=email,subject='Re: Charging',body='Correction: wrong serial.'),
               dict(id='m3',sender=email,body='Any news?')]
        view={'thread_id':'correction','turns':turns}
        for subject,keep in (('答复： Fwd: AW: CHARGING',False),('Re: New details',True),
                             ('Re: Label '+SERIAL.upper(),False),('Re: Label '+SECOND,True),
                             ('Re: '+SERIAL+' and '+SECOND,True)):
            with self.subTest(subject=subject):
                turns[-1]['subject']=subject
                self.assertEqual(customer_inquiry.serial_subject(
                    view,dict(turns[-1]),mailbox,email,turns=turns),subject if keep else '')

    def test_same_model_in_body_preserves_manual_serial_after_subject_or_photo(self):
        store=feature_routes.store()
        settings=SimpleNamespace(llm_api_key='mock',llm_provider='mock',llm_model='mock')
        async def identify(**kwargs):
            return SimpleNamespace(raw_text=json.dumps({
                'models':[{'name':'Break X1','message_id':'m1'}],'fact_ids':[],
                'issue':'Charging','reason':'The customer identifies the model in m1.'}))

        for method in ('email_subject','attachment'):
            for value in (SECOND,''):
                with self.subTest(method=method,clear=not value):
                    tid=method+('-edit' if value else '-clear')
                    email=tid+'@example.com'
                    first=dict(id='m1',sender=email,subject='Charging',body='It will not charge.')
                    view={'thread_id':tid,'turns':[first]}
                    if method=='email_subject':
                        first['subject']='Break X1 SN: '+SERIAL
                    else:
                        label=dict(filename='label.png',mime_type='image/png')
                        first['attachments']=[label]
                        view['attachment_readings']=[image_evidence.local(dict(
                            **label,message_id='m1',index=0,kind='image',status='read',engine='tesseract',
                            confidence=.98,text='Model: Break X1\nSN: '+SERIAL))]
                    inquiry=asyncio.run(inquiry_resolution.resolve(
                        store,view,email,settings,SimpleNamespace(generate_with_tools=identify)))
                    self.assertEqual(inquiry['model_sources'],[
                        {'model':'Break X1','method':method,'message_id':'m1'}])
                    for serial in ([SECOND] if value else [SECOND,'']):
                        saved=customer_profiles.manual_save(store,email,{'serial_number':serial},[],
                            store.customer(email)['revision'],'operator',tid,inquiry_revision=inquiry['revision'])
                        inquiry=saved['inquiry']
                    self.assertIs(inquiry['sn_manual'],True)
                    view['turns'].append(dict(id='m2',sender=email,body='My Break X1 still will not charge.'))
                    followup=customer_inquiry.ensure(store,view,email)
                    self.assertEqual(followup['latest_message_id'],'m2')
                    self.assertEqual(followup['models'],['Break X1'])
                    self.assertIs(followup['sn_manual'],True)
                    profile=store.customer(email)
                    source=profile['sources']['serial_number']
                    self.assertEqual((source['method'],source['message_id']),('manual','m1'))
                    self.assertEqual(profile['fields']['serial_number'],value)
                    summary,ambiguous,sources=customer_inquiry.product_summary(
                        view,email,followup,profile,store.mailbox,True)
                    self.assertNotIn('serial_number',ambiguous)
                    if value:
                        self.assertEqual(summary['serial_number'],value)
                        self.assertEqual(sources['serial_number'],source)
                    else:
                        self.assertNotIn('serial_number',summary)
                        self.assertNotIn('serial_number',sources)

    def test_manual_correction_and_clear_cover_earlier_and_same_turn_serials(self):
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        first=self.data['turns'][0]
        self.data['turns'].append({**first,'id':'m1','body':'Break X1. SN: '+SERIAL})
        archive=mail_sync.store()
        def reopen():
            archive.save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[])
            return self.profile()
        edited=self.save(reopen(),SECOND)
        self.assertEqual(edited.status_code,200,edited.text)
        self.data['turns'].append({**first,'id':'m2','body':'My Break X1 still fails.'})
        followup=reopen()
        profile=followup['profile']
        self.assertEqual(profile['product_summary']['serial_number'],SECOND)
        self.assertEqual(profile['product_summary_sources']['serial_number']['message_id'],'m1')
        self.assertNotIn('serial_number',profile['ambiguous_fields'])
        cleared=self.save(followup,'')
        self.assertEqual(cleared.status_code,200,cleared.text)
        self.data['turns'].append({**first,'id':'m3','body':'Any news on my Break X1?'})
        profile=reopen()['profile']
        self.assertNotIn('serial_number',profile['product_summary'])
        self.assertNotIn('serial_number',profile['ambiguous_fields'])
        self.assertEqual(profile['sources']['serial_number']['message_id'],'m2')

    def test_intervening_serial_after_manual_decision_is_not_ignored(self):
        models=['Break X1']
        first={**self.data['turns'][0],'id':'m1','body':'My Break X1.'}
        self.data['turns']=[first,{**first,'id':'m2','body':'Serial Number: '+SECOND},
                            {**first,'id':'m3','body':'Any news?'}]
        source=dict(method='manual',thread_id='t1',message_id='m1',inquiry_models=models)
        inquiry=dict(models=models,latest_message_id='m3',topic_start_message_id='m1',sn_manual=True)
        for value in (SERIAL,''):
            with self.subTest(value=value):
                profile={'fields':{'serial_number':value},'sources':{'serial_number':source}}
                summary,ambiguous,sources=customer_inquiry.product_summary(
                    self.data,'alex@example.com',inquiry,profile,feature_routes.store().mailbox,True)
                self.assertEqual(summary['serial_number'],SECOND)
                self.assertEqual(sources['serial_number']['message_id'],'m2')
                self.assertNotIn('serial_number',ambiguous)

    def test_after_reading_shares_archive_requirement_and_stops_on_change(self):
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG='enabled',METABASE_SHIPMENT_CONFIG='enabled'), \
                patch.object(devices,'mailboxes'), patch.object(mail_sync,'store') as archive, \
                patch.object(devices,'lookup') as activation, patch('app.shipment_channel.lookup') as shipment:
            for snapshot,reason in ((self.data,'changed'),(self.data,''),(None,'')):
                with self.subTest(archived=snapshot is not None,reason=reason):
                    archive.reset_mock()
                    activation.reset_mock()
                    shipment.reset_mock()
                    archive.return_value.get.return_value=snapshot
                    activation.return_value=devices.result('unavailable',reason)
                    devices.after_reading(self.data)
                    archive.return_value.get.assert_called_once_with('t1')
                    activation.assert_called_once()
                    self.assertIs(activation.call_args.kwargs['require_archived'],snapshot is not None)
                    if reason=='changed':
                        shipment.assert_not_called()
                    else:
                        shipment.assert_called_once_with(*activation.call_args.args,require_archived=snapshot is not None)

    def test_deletion_between_activation_and_shipment_blocks_stale_lookup(self):
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        self.profile()
        config={'origin':'https://metabase.example.test','mailbox_ids':['default']}
        def finish_activation(*args,**kwargs):
            mail_sync.store().remove('t1')
            return devices.result('not_found')
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG='enabled',METABASE_SHIPMENT_CONFIG=json.dumps(config),
                        METABASE_API_KEY='synthetic'), patch.object(devices,'mailboxes') as boxes, \
                patch.object(devices,'lookup',side_effect=finish_activation) as activation, \
                patch('app.shipment_channel.fetch') as fetch:
            boxes.current.get.return_value.box={'id':'default','email':feature_routes.store().mailbox}
            devices.after_reading(self.data)
            activation.assert_called_once()
            boxes.recheck.assert_called_once()
            fetch.assert_not_called()

    def test_deleted_thread_during_lookup_releases_claim_and_rejects_stale_view(self):
        def server(request):
            mail_sync.store().remove('t1')
            return httpx.Response(200,json=page([{'sn':SERIAL,'actAt':'2026-02-02'}]))
        fetch=self.configure(server)
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        response=self.client.get('/review/threads/t1/activation',headers=test_api.HEADERS)
        fetch.assert_called_once()
        self.assertEqual(response.json(),devices.result('unavailable','changed'))
        store=feature_routes.store()
        with store.db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM company_serial_cache').fetchone())
        args=(store,self.data,'alex@example.com')
        self.assertEqual(devices.confirmed(*args,require_archived=True),('','','changed'))
        self.assertEqual(devices.confirmed(*args),('m-t1',SERIAL,''))

    def test_deleted_thread_on_final_check_discards_completed_cache_entry(self):
        self.fixture(text='Serial Number: '+SERIAL)
        self.configure(lambda request:httpx.Response(200,json=page([])))
        original=devices.confirmed
        def check(*args,**kwargs):
            if check_call.call_count==3:
                mail_sync.store().remove('t1')
            return original(*args,**kwargs)
        with patch.object(devices,'confirmed',side_effect=check) as check_call:
            response=self.client.get('/review/threads/t1/activation',headers=test_api.HEADERS)
        self.assertEqual(response.json(),devices.result('unavailable','changed'))
        with feature_routes.store().db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM company_serial_cache').fetchone())

    def test_missing_or_conflicting_inputs_and_mailbox_allowlist(self):
        fetch=self.configure(lambda r:httpx.Response(200,json=page([])))
        self.fixture(text='I have a Break X1, code prefix BKX1.')
        self.assertNotEqual(self.profile()['activation']['status'],'found')
        self.fixture(text='Serial Number: '+SERIAL+'\nSerial Number: '+SECOND)
        self.assertEqual(self.profile()['activation']['status'],'conflict')
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(dict(CONFIG,mailbox_ids=['different']))):
            self.assertEqual(self.profile()['activation']['reason'],'mailbox_not_enabled')
        self.assertEqual(self.client.get('/review/threads/t1/activation').status_code,401)
        fetch.assert_not_called()

    def test_saved_truncated_known_serial_is_kept_without_company_query(self):
        provider=self.configure(lambda req:httpx.Response(200,json=page([])))
        self.fixture(text='My device has a playback problem.')
        self.data['turns'][0]['attachments']=[]
        mail_sync.store().save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[])
        profile=self.profile()
        for value in ('BKX1', 'BKX1a', 'BKX1-', 'GDS02b', 'SLX01z'):
            with self.subTest(value=value):
                saved=self.save(profile,value)
                self.assertEqual(saved.status_code,200,saved.text)
                self.assertEqual(saved.json()['activation']['reason'],'no_confirmed_serial')
                profile=self.profile()
                self.assertEqual(profile['profile']['product_summary']['serial_number'],value)
                self.assertEqual(profile['activation']['reason'],'no_confirmed_serial')
        provider.assert_not_called()
        self.assertTrue(devices.queryable_serial('LEGACY-100093'))

    def test_ocr_repair_after_open_triggers_lookup_without_another_request(self):
        import asyncio,base64
        from app import main
        fetch=self.configure(lambda request:httpx.Response(200,json=page([])))
        file=self.fixture(text='My Break X1. The unit label is attached.')
        raw={'messages':[{'id':'m-t1','threadId':'t1','payload':{'parts':[{'filename':file['filename'],'mimeType':'image/png',
                        'body':{'data':base64.urlsafe_b64encode(b'synthetic pixels').decode()}}]}}]}
        mail_sync.store().save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[],raw)
        entered,release=threading.Event(),threading.Event()
        def decode(*args):
            entered.set();release.wait(5)
            return dict(status='read',kind='image',engine='tesseract',confidence=.98,text='SN: '+SERIAL)
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='http://testserver') as client:
                first=await client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS)
                self.assertEqual(first.status_code,200,first.text)
                self.assertTrue(entered.is_set())
                self.assertNotEqual(first.json()['activation']['status'],'found')
                jobs=list(docs._photo_repairs.values())
                self.assertTrue(jobs)
                release.set()
                await asyncio.wait_for(asyncio.gather(*jobs),5)
        with patch.object(docs,'read_document',side_effect=decode):
            try:asyncio.run(run())
            finally:release.set()
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[1],SERIAL)

    def test_http_access_logging_keeps_unrelated_requests_and_omits_private_serial(self):
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_TOKEN='private-fake-test-token'):
            with self.assertLogs('httpx',level='INFO') as logs:
                lookup=devices.fetch(CONFIG,SERIAL,transport=httpx.MockTransport(lambda _:
                    httpx.Response(200,json=page([]))))
                with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(204))) as ordinary:
                    ordinary.get('https://public.example.test/ordinary-health')
            self.assertEqual(lookup['status'],'not_found')
            captured=' '.join(logs.output)
            self.assertIn('ordinary-health',captured)
            for private in [SERIAL,'admin-api-test.ikarao.com','private-fake-test-token']:
                self.assertNotIn(private,captured)

    def test_formal_device_registration_uses_unique_complete_ascii_code(self):
        cfg={**CONFIG,'environment':'production','url':devices.PRODUCTION_URL}
        source='GDx2m31415926535'
        entered=source.upper()
        stamp='2025-07-10 09:37:21'
        record={'sn':source,'actAt':stamp,'owner_email':'private@example.test'}
        def query(serial,rows,total=None,status=200):
            def remote(request):
                self.assertEqual(json.loads(request.content)['sn'],serial)
                return httpx.Response(status,json=page(rows,total))
            with patch.dict(os.environ,COMPANY_SN_PRODUCTION_AUTHORIZATION='mock-authorization'):
                return devices.fetch(cfg,serial,transport=httpx.MockTransport(remote))
        self.assertEqual(query(entered,[record]),devices.result('found',first_activated_at=stamp))
        self.assertEqual(query(entered,[record,{**record,'sn':entered}])['status'],'conflict')
        self.assertEqual(query(entered,[record],3)['reason'],'incomplete_response')
        for wrong in [entered[:-1],entered[:-1]+'6',entered+'0',entered.replace('M','N'),
                      entered.replace('2','02',1)]:
            self.assertEqual(query(wrong,[record])['status'],'not_found')
        self.assertEqual(query(entered,[{**record,'sn':source.replace('m','ｍ')}])['status'],'not_found')
        self.assertEqual(query('LEGACYabc123',[{**record,'sn':'LEGACYABC123'}])['status'],'not_found')
        self.assertEqual(query(entered,[{**record,'actAt':None}])['reason'],'missing_activation_time')
        self.assertEqual(query(entered,[],status=403)['reason'],'permission_denied')

    def test_transport_statuses_and_response_shapes(self):
        good={'sn':SERIAL,'actAt':'2026-02-02'}
        cases=[(200,[], 'not_found',''),(200,[good,good],'conflict','multiple_matches'),
               (200,[dict(good,sn=SERIAL.upper())],'not_found',''),
               (200,[dict(good,actAt=None)],'found','missing_activation_time'),
               (200,[dict(good,actAt='')],'found','missing_activation_time'),
               (200,[dict(good,actAt='today')],'error','unexpected_response'),
               (403,[],'error','permission_denied'),(429,[],'error','rate_limited'),(404,[],'error','upstream_error')]
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_TOKEN='synthetic'):
            for status,rows,wanted,reason in cases:
                with self.subTest(wanted=wanted,reason=reason):
                    r=devices.fetch(CONFIG,SERIAL,transport=httpx.MockTransport(lambda _:
                        httpx.Response(status,json=page(rows))))
                    self.assertEqual((r['status'],r.get('reason','')),(wanted,reason))
            def timeout(_):raise httpx.ReadTimeout('private message')
            self.assertEqual(devices.fetch(CONFIG,SERIAL,transport=httpx.MockTransport(timeout)),devices.result('error','timeout'))
            self.assertEqual(devices.extract(page([good],2),SERIAL)['reason'],'incomplete_response')
            self.assertEqual(devices.extract(page([dict(good,sn=SECOND),good]),SERIAL)['first_activated_at'],'2026-02-02')
            for bad in [True,-1,None]:self.assertEqual(devices.extract({'data':{'records':[],'total':bad}},SERIAL)['status'],'error')

    def test_static_key_deadline_before_and_during_device_request(self):
        def late_body():
            clock.monotonic.return_value=11
            yield json.dumps(page([])).encode()
        def server(request):
            self.assertEqual(request.extensions['timeout'],httpx.Timeout(0.5).as_dict())
            return httpx.Response(200,content=late_body())
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_TOKEN='synthetic'),patch.object(devices,'time') as clock:
            clock.monotonic.return_value=10
            transport=httpx.MockTransport(server)
            for deadline in (10,10.5):
                self.assertEqual(devices.fetch(CONFIG,SERIAL,transport=transport,deadline=deadline),
                                 devices.result('error','timeout'))

    def test_activation_stops_on_one_late_byte_and_rejects_encoded_body(self):
        def drip():
            yield b'{'
            clock.monotonic.return_value=14
            yield b' '
            self.fail('activation read beyond deadline')
        def server(request):
            self.assertEqual(request.headers['Accept-Encoding'],'identity')
            self.assertEqual(request.extensions['timeout'],httpx.Timeout(2).as_dict())
            return response
        with patch.object(devices,'time') as clock:
            for encoding,reason in (('identity','timeout'),('gzip','unexpected_response')):
                with self.subTest(encoding=encoding):
                    clock.monotonic.return_value=10
                    response=httpx.Response(200,headers={'Content-Encoding':encoding},content=drip())
                    actual=devices.fetch_authorized(CONFIG,SERIAL,'synthetic',httpx.MockTransport(server),deadline=13)
                    self.assertEqual(actual,devices.result('error',reason))
                    self.assertTrue(response.is_closed)

    def test_new_service_credential_cannot_reuse_previous_authorization(self):
        def server(req):
            if req.headers['Authorization']=='test-restricted':return httpx.Response(403)
            return httpx.Response(200,json=page([{'sn':SERIAL,'actAt':'2026-02-02'}]))
        fetch=self.configure(server)
        self.fixture(text='Serial Number: '+SERIAL)
        self.assertEqual(self.profile()['activation']['status'],'found')
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_TOKEN='test-restricted'):
            denied=self.profile()['activation']
            self.assertEqual(denied['reason'],'permission_denied')
            self.assertIsNone(denied['first_activated_at'])
        self.assertEqual(fetch.call_count,2)

    def test_demo_wire_contract_cannot_connect_to_any_live_server(self):
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_TOKEN='dummy'),patch.object(httpx,'HTTPTransport') as network:
            closed=devices.fetch(CONFIG,SERIAL)
            self.assertEqual(closed['status'],'unconfigured')
            network.assert_not_called()
            for cfg in (dict(CONFIG,environment='production',url='https://formal.example.test/sysDevice/list'),
                        dict(CONFIG,environment='production',url='https://admin.ikarao.com/device/list')):
                with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(cfg)):
                    with self.assertRaises(ValueError):devices.configuration()
            network.assert_not_called()

    def test_verified_production_route_uses_only_server_service_authorization(self):
        config=dict(CONFIG,environment='production',url=devices.PRODUCTION_URL)
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        seen=[]
        def official(request):
            seen.append(json.loads(request.content))
            self.assertEqual(str(request.url),'https://admin-api.ikarao.com/sysDevice/list')
            self.assertEqual(request.method,'POST')
            self.assertEqual(request.headers['Content-Type'],'application/json;charset=UTF-8')
            self.assertEqual(request.headers['Authorization'],'synthetic-production-readonly')
            self.assertNotIn('Cookie',request.headers)
            return httpx.Response(200,json=page([{'sn':SERIAL.upper(),'actAt':'2026-03-11 18:04:22',
                'countryFilter':'PRIVATE-COUNTRY','updateTime':'PRIVATE-UPDATED','address':'PRIVATE-STREET'}]))
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(config),COMPANY_SN_LOOKUP_TOKEN='demo-only',
                        COMPANY_SN_PRODUCTION_AUTHORIZATION=''),patch.object(devices,'activation_provider') as demo, \
                patch.object(httpx,'HTTPTransport',side_effect=lambda **opts:httpx.MockTransport(official)) as network:
            closed=self.profile()['activation']
            self.assertEqual(closed['reason'],'missing_service_authorization')
            network.assert_not_called()
            with patch.dict(os.environ,COMPANY_SN_PRODUCTION_AUTHORIZATION='synthetic-production-readonly'):
                response=self.profile()
                current=response['activation']
                self.assertEqual(current['environment'],'production')
                self.assertEqual(current['first_activated_at'],'2026-03-11 18:04:22')
                self.assertEqual(set(current),{'environment','serial_number','message_id','first_activated_at','status'})
                self.assertNotIn('PRIVATE-',json.dumps(response))
                self.profile()
            self.assertEqual(seen,[dict(current=1,size=2,sn=SERIAL,email='',countryFilter='',model='',actStartDate='',actEndDate='')])
            demo.assert_not_called()
            network.assert_called_once_with(trust_env=False,retries=0)

    def test_failed_production_lookup_never_uses_demo_or_redirect_destination(self):
        config=dict(CONFIG,environment='production',url=devices.PRODUCTION_URL)
        self.fixture(text='Serial Number: '+SERIAL)
        def redirect(req):
            self.assertEqual(req.url.host,'admin-api.ikarao.com')
            return httpx.Response(302,headers={'Location':devices.DEMO_URL})
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(config),COMPANY_SN_PRODUCTION_AUTHORIZATION='dummy'), \
                patch.object(devices,'activation_provider') as demo, \
                patch.object(httpx,'HTTPTransport',return_value=httpx.MockTransport(redirect)) as network:
            self.assertEqual(self.profile()['activation']['reason'],'upstream_error')
            network.assert_called_once()
            demo.assert_not_called()

    def test_unbound_workbench_will_not_even_read_a_previous_demo_success(self):
        self.fixture(text='My Break X1. Serial Number: '+SERIAL)
        self.configure(lambda _:httpx.Response(200,json=page([{'sn':SERIAL,'actAt':'2026-01-02'}])))
        self.assertEqual(self.profile()['activation']['status'],'found')
        with patch.object(devices,'activation_provider',None),patch.object(devices,'claim') as cache:
            closed=self.profile()['activation']
            self.assertEqual(closed['status'],'unconfigured')
            self.assertIsNone(closed['first_activated_at'])
            cache.assert_not_called()

    def test_no_cross_environment_defaults(self):
        for cfg in [dict(CONFIG,environment='production'),dict(CONFIG,url='https://unknown.example.test/sysDevice/list'),
                    dict(CONFIG,url=CONFIG['url']+'?sn=fake'),dict(CONFIG,url=CONFIG['url'].replace('https:','http:'))]:
            with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(cfg),COMPANY_SN_LOOKUP_TOKEN='dummy'):
                with self.assertRaises(ValueError):devices.configuration()

class LookupMailboxPermissions(unittest.TestCase):
    def test_same_thread_and_serial_in_two_mailboxes_require_separate_queries_and_current_membership(self):
        import test_mailboxes_backend
        from app import mailboxes
        fx=test_mailboxes_backend.Mailboxes()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.addCleanup(fx.tearDown)
        fx.add()
        fx.change(member_ids=[fx.uid])
        ids=[fx.first['id'],fx.second['id']]
        path='/review/threads/t1/customer-profile'
        for box in [fx.first,fx.second]:
            with mailboxes.init().connection() as db:row=mailboxes.load(db,box['id'])
            ctx=mailboxes.current.set(mailboxes.bind(row))
            try:test_photo_serial.SerialPhoto.fixture(fx,text='My Break X1. Serial Number: '+SERIAL)
            finally:mailboxes.current.reset(ctx)
        entered,release=threading.Event(),threading.Event()
        count=[]
        def fake(cfg,sn):
            self.assertEqual(sn,SERIAL)
            source=mailboxes.current.get().box['id']
            count.append(source)
            if source==ids[1]:
                entered.set()
                self.assertTrue(release.wait(6))
            return devices.result('found',first_activated_at='2026-02-03')
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(dict(CONFIG,mailbox_ids=ids)),COMPANY_SN_LOOKUP_TOKEN='mock'), \
                patch.object(devices,'activation_provider',side_effect=fake):
            first=fx.staff.get(path,headers=fx.h(fx.first))
            self.assertEqual(first.json()['activation']['status'],'found')
            with ThreadPoolExecutor(max_workers=1) as pool:
                second=pool.submit(fx.staff.get,path,headers=fx.h())
                try:
                    self.assertTrue(entered.wait(5))
                    fx.change(member_ids=[])
                finally:release.set()
                denied=second.result()
                self.assertEqual(denied.status_code,403)
                self.assertNotIn('2026-02-03',denied.text)
            self.assertEqual(fx.staff.get(path,headers=fx.h()).status_code,403)
            self.assertEqual(count,ids)
