"""Verified production request shape on a mock transport, authenticated profile GET/PUT, and Chrome."""
import argparse
import json
import os
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

import httpx
from app import document_reading, feature_routes, image_evidence, mail_sync
from browser_fixture import synthetic_page
from test_api import HEADERS
from test_company_device_lookup import DeviceLookup

ROOT=Path(__file__).resolve().parents[1]
TID='case02'
MID='message02'
FIRST='BKX1c25120800011'
SECOND='BKX1d25120800012'
FILE={'filename':'Label.png','mime_type':'image/png'}


def run(out,reading='high'):
    format_reading=reading!='high'
    assert not (ROOT/'.env').exists()
    html=(ROOT/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(ROOT/'app/static/workbench_features.js').read_text())
    fixtures='\n'.join((ROOT/'tests'/f).read_text() for f in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
    html=html.replace('<script nonce="__NONCE__">','<script>window.nativeFixtureFetch=window.fetch.bind(window);'+fixtures.replace('</script>',r'<\/script>')+'</script><script>',1).replace('\ninit();','\nbootFastInbox();')
    with ExitStack() as st:
        fx=DeviceLookup()
        fx.setUp()
        st.callback(fx.doCleanups)
        st.callback(fx.tearDown)
        mode='found'; calls=[]; profiles=[]; hold=False; wrong_binding=False; wrong_report=False; missing_env=False; delayed=[]; errors=[]
        wrong_proof={}
        def mock_company(req):
            assert req.method=='POST' and str(req.url)=='https://admin-api.ikarao.com/sysDevice/list'
            assert req.headers.get('Content-Type','').lower().replace(' ','')=='application/json;charset=utf-8'
            assert req.headers.get('Authorization')=='synthetic-ui-only' and 'cookie' not in req.headers
            payload=json.loads(req.content)
            serial=payload['sn']
            assert payload=={'sn':serial,'current':1,'size':2,'email':'','countryFilter':'','model':'','actStartDate':'','actEndDate':''}
            calls.append(serial)
            code={'denied':403,'error':503}.get(mode,200)
            if code!=200:return httpx.Response(code)
            when=None if mode=='no_date' else '2026-11-18 14:32:06' if serial==FIRST else '2026-12-01T19:08:01+08:00'
            row={'sn':serial,'actAt':when,'address':'Private street, never for display','region':'CN-SH',
                 'updateTime':'2029-01-23','createTime':'2023-03-17','email':'device-owner@example.test'}
            items={'missing':[],'conflict':[row,row]}.get(mode,[row])
            return httpx.Response(200,json={'code':200,'data':{'total':len(items),'records':items}})
        config={'environment':'production','url':'https://admin-api.ikarao.com/sysDevice/list','mailbox_ids':['default']}
        st.enter_context(patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(config),
                                    COMPANY_SN_PRODUCTION_AUTHORIZATION='synthetic-ui-only',COMPANY_SN_LOOKUP_TOKEN='synthetic-demo-only'))
        st.enter_context(patch.object(httpx,'HTTPTransport',side_effect=lambda **kwargs:httpx.MockTransport(mock_company)))
        def mock_report(req):
            assert req.method=='POST' and str(req.url)=='https://shipment.example.test/api/dataset'
            query=json.loads(req.content)['query']
            serial=query['filter'][1][2]
            assert query['source-table']=='card__210' and query['fields'][0][1]=='sn'
            if serial.endswith('00013'):return httpx.Response(503)
            if serial==FIRST:values=['亚马逊']
            elif serial==SECOND:values=['沃尔玛']
            else:
                values={'missing':['独立站'],'error':['线下'],'conflict':['独立站','亚马逊']}.get(mode,[])
            rows=[[serial,v] for v in values]+[[serial.swapcase(),'沃尔玛']]
            return httpx.Response(200,json={'status':'completed','data':{'cols':[{'name':'sn'},{'name':'channel'}],'rows':rows}})
        st.enter_context(patch.dict(os.environ,METABASE_SHIPMENT_CONFIG=json.dumps({'origin':'https://shipment.example.test','mailbox_ids':['default']}),
                                    METABASE_API_KEY='synthetic-report-only'))
        st.enter_context(patch.object(httpx,'Client',partial(httpx.Client,transport=httpx.MockTransport(mock_report))))
        turn=dict(id=MID,role='customer',sender='case02@example.test',body='The label is attached.',attachments=[FILE])
        fx.data.update(thread_id=TID,latest_customer_message_id=MID,turns=[turn],to='case02@example.test')
        third='BKX1a25120800013'
        existing=dict(fx.data,thread_id='case03',latest_customer_message_id='message03',to='case03@example.test',
                      turns=[dict(id='message03',role='customer',sender='case03@example.test',body='Serial Number: '+third)])
        fx.gmail.read_review_thread.side_effect=lambda tid:existing if tid=='case03' else fx.data
        for conversation in (fx.data, existing):
            mail_sync.store().save(conversation,{'reply_state':'pending','customer':conversation['to']},[])
        pool=st.enter_context(ThreadPoolExecutor(1))
        page=st.enter_context(synthetic_page(out,viewport={'width':1500,'height':870}))
        page.set_default_timeout(7000);page.on('pageerror',lambda e:errors.append(str(e)))
        def route(r):
            if r.request.url=='https://fixture.test/workbench':
                return r.fulfill(content_type='text/html',body=html)
            path=urlsplit(r.request.url).path
            if path not in (f'/review/threads/{TID}/customer-profile','/review/threads/case03/customer-profile'):return r.abort()
            args={'json':r.request.post_data_json} if r.request.post_data else {}
            res=pool.submit(fx.client.request,r.request.method,path,headers=HEADERS,**args).result(timeout=8)
            assert res.status_code==200,res.text
            value=res.json();profiles.append(r.request.method)
            if wrong_proof:
                value['profile']['product_summary_sources']['serial_number'].update(wrong_proof)
            projection=value.get('activation',{})
            assert set(projection)<={'status','reason','first_activated_at','serial_number','message_id','environment'}
            projected=json.dumps(projection)
            for private in ('device-owner@example.test','Private street','CN-SH','2029-01-23','2023-03-17'):
                assert private not in projected
            if wrong_report and value.get('shipment_channel',{}).get('status')=='found':
                value['shipment_channel']['serial_number']=value['shipment_channel']['serial_number'].swapcase()
            if missing_env:projection.pop('environment',None)
            if wrong_binding and value.get('activation',{}).get('status')=='found':
                value['activation']['serial_number']=FIRST.swapcase()
            if hold:delayed.append((r,value));return
            r.fulfill(json=value)
        page.route('**/*',route);page.goto('https://fixture.test/workbench')
        loc,wait=page.locator,page.wait_for_function
        wait("selected?.thread_id==='case01'&&!selected.fromList")
        page.evaluate("""file=>{
          const original=window.fetch,v=fixture.inbox[1];v.thread.turns[0].attachments=[file];v.readings=[];
          fixture.inbox[2].body='Existing saved reply.';
          window.fetch=(url,opt)=>['case02','case03'].some(t=>String(url).endsWith(t+'/customer-profile'))?window.nativeFixtureFetch(url,opt):original(url,opt);
        }""",FILE)
        field=loc('#activation-time');note=loc('#activation-status')
        assert loc('#activation-toggle, #activation-details').count()==0
        def select(tid):loc('[data-id="'+tid+'"]').click()
        def summary(expected):
            wait("v=>document.querySelector('#activation-time').innerText===v && document.querySelector('#customer-profile-panel').getAttribute('aria-busy')!=='true'",arg=expected,timeout=10000)
        def reason(text):
            wait("v=>document.querySelector('#activation-status').textContent.includes(v)",arg=text)
            summary('—')
        def channel(expected):
            wait("v=>document.querySelector('#customer-profile-view .device-identifiers > div:last-child dd')?.innerText===v",arg=expected)
        def edit_sn(value):
            loc('#customer-edit').click();loc('#customer-serial_number').fill(value);loc('#customer-profile-save').click()
        select('case03');summary('2026-12-01T19:08:01+08:00');assert calls==[third]
        channel('—')  # Device time survives a report service failure.
        calls.clear()
        select(TID);reason('请先核对');assert not calls
        loc('#editor').fill('My unsaved reply remains here.')
        rr=image_evidence.local(dict(FILE,message_id=MID,index=0,kind='image',status='read',engine='ocr',confidence={'high':.99,'low':.3,'unscored':None}[reading],
                                     text='Serial Number: '+FIRST,image_engine=document_reading.IMAGE_ENGINE))
        if format_reading:mode='missing'
        mail_sync.store().save_message_reading(TID,document_reading.ENGINE,rr)
        if format_reading:
            reason('未匹配到')
            serial=loc('.serial-field dd')
            assert serial.inner_text()==FIRST and calls==[FIRST]
            def recheck(next_mode):
                nonlocal mode
                mode=next_mode
                # Expire only the simulated lookup in our isolated test database.
                with feature_routes.store().db() as db:db.execute('DELETE FROM company_serial_cache')
                page.evaluate("void document.querySelector('#customer-retry').onclick()")
            for next_mode,label in [('denied','没有获得'),('error','未取得结果'),('conflict','不同记录'),('no_date','没有激活时间')]:
                recheck(next_mode);reason(label)
                assert serial.inner_text()==FIRST and loc('#editor').input_value()=='My unsaved reply remains here.'
            with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=''):
                page.evaluate("document.querySelector('#customer-retry').onclick()")
                reason('尚未连接')
                assert serial.inner_text()==FIRST
            calls.clear();recheck('found')
        summary('2026-11-18 14:32:06');assert calls==[FIRST]
        if not format_reading:channel('Amazon')
        if format_reading:
            assert serial.inner_text()==FIRST and '客户附件 · 完整 SN 读数' in loc('#customer-candidates').text_content()
            loc('#customer-edit').click();assert loc('#customer-serial_number').input_value()==FIRST
            loc('#customer-edit-cancel').click()
            for change in [{'message_id':'another'}, {'thread_id':'another'}, {'index':1},
                           {'attachment':'different.png'}, {'value':'another'}, {'method':'unknown'}, {'reading_status':'failed'}]:
                wrong_proof=change
                page.evaluate("document.querySelector('#customer-retry').onclick()")
                assert serial.inner_text()=='—' and field.inner_text()=='—',change
            wrong_proof={}
            page.evaluate("document.querySelector('#customer-retry').onclick()")
            summary('2026-11-18 14:32:06')
            values=page.evaluate('''()=>{
              const turn=selected.turns.find(t=>t.id===selected.latest_customer_message_id);
              const sender=turn.sender;
              try{
                turn.sender='another@example.test';showThread(selected);
                return document.querySelector('.serial-field dd').innerText;
              }finally{turn.sender=sender;showThread(selected)}
            }''')
            assert values=='—' and serial.inner_text()==FIRST and loc('#editor').input_value()=='My unsaved reply remains here.'
            print('PASS current attachment SN remains visible and editable across missing, denied, error, conflicting records, missing activation time and unconfigured service',flush=True)
        assert field.locator('..').locator('dt').inner_text()=='激活时间'
        assert field.is_visible() and 'Private street' not in page.locator('body').text_content()
        styles=page.evaluate("""()=>[document.querySelector('#activation-time'),document.querySelector('.device-purchase > div:last-child dd')].map(el=>{
            const style=getComputedStyle(el);return [style.fontSize,style.borderRadius,style.borderStyle,style.padding]})""")
        assert styles[0]==styles[1],styles
        assert loc('#editor').input_value()=='My unsaved reply remains here.'
        page.screenshot(path=out/'activation-field.png')
        select('case20');select(TID);summary('2026-11-18 14:32:06');assert calls==[FIRST]
        print('PASS no-SN, late OCR, automatic company lookup, scoped reopen, single read per confirmed serial, untouched draft',flush=True)
        loc('#editor').fill('Manual reply before correction.')
        edit_sn(SECOND);summary('2026-12-01T19:08:01+08:00');channel('Walmart');assert calls==[FIRST,SECOND]
        assert loc('#editor').input_value()=='Manual reply before correction.'
        assert field.inner_text()=='2026-12-01T19:08:01+08:00'
        for i,(mode,label) in enumerate([('no_date','没有激活时间'),('missing','未匹配到'),('conflict','匹配到不同记录'),('denied','没有获得'),('error','未取得结果')]):
            edit_sn('BKX1a251201%05d'%i);reason(label)
            channel({'missing':'Shopify','error':'线下','conflict':'Amazon、Shopify'}.get(mode,'—'))
            assert field.inner_text()=='—' and 'CN-SH' not in note.text_content()
        mode='found';edit_sn('');reason('请先核对')
        assert len(calls)==7 and loc('#editor').input_value()=='Manual reply before correction.'
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=''):
            edit_sn(SECOND);reason('尚未连接')
        # A configuration pointing at the device webpage cannot be used as the API endpoint.
        fake_cfg={'environment':'production','url':'https://admin.ikarao.com/device/list','mailbox_ids':['default']}
        before=len(calls)
        with patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps(fake_cfg)):
            page.evaluate("document.querySelector('#customer-retry').onclick()")
            reason('尚未连接')
            assert len(calls)==before and '2026-' not in field.inner_text()
        with patch.dict(os.environ,COMPANY_SN_PRODUCTION_AUTHORIZATION=''):
            page.evaluate("document.querySelector('#customer-retry').onclick()")
            reason('缺少正式后台')
            assert len(calls)==before and '2026-' not in field.inner_text()
        print('PASS missing production grant cannot use a separate Demo credential, cached dates or another endpoint',flush=True)
        print('PASS actual manual save queries exactly once, clear sends no query, permissions, empty, multiple, missing time, unconfigured and error',flush=True)
        hold=True
        page.evaluate("void document.querySelector('#customer-retry').onclick()")
        page.wait_for_timeout(200);assert delayed
        select('case20');wait("selected?.thread_id==='case20'")
        hold=False
        for r,v in delayed:r.fulfill(json=v)
        page.wait_for_timeout(200)
        assert field.inner_text()=='—' and 'CN-SH' not in note.text_content() and not errors,errors
        delayed.clear();select(TID);summary('2026-12-01T19:08:01+08:00')
        loc('#editor').fill('Typed while the first lookup returned late.')
        hold=True;page.evaluate("void document.querySelector('#customer-retry').onclick()")
        page.wait_for_timeout(180);assert delayed
        select('case20');wait("selected?.thread_id==='case20'")
        hold=False;select(TID);summary('2026-12-01T19:08:01+08:00')
        loc('#editor').fill('Typed while the first lookup returned late.')
        edit_sn(FIRST);summary('2026-11-18 14:32:06')
        for r,v in delayed:r.fulfill(json=v)
        page.wait_for_timeout(100)
        assert '2026-11-18' in field.inner_text() and loc('#editor').input_value()=='Typed while the first lookup returned late.'
        wrong_binding=True;page.evaluate("document.querySelector('#customer-retry').onclick()")
        reason('已变化');assert 'CN-SH' not in note.text_content()
        wrong_binding=False;missing_env=True
        seen=len(profiles);page.evaluate("document.querySelector('#customer-retry').onclick()")
        reason('已变化');assert len(profiles)>seen
        assert '2026-11-18' not in field.inner_text()
        missing_env=False;wrong_report=True
        page.evaluate("document.querySelector('#customer-retry').onclick()")
        summary('2026-11-18 14:32:06');channel('—')
        assert loc('#editor').input_value()=='Typed while the first lookup returned late.'
        wrong_report=False
        page.evaluate("document.querySelector('#customer-retry').onclick()")
        summary('2026-11-18 14:32:06');channel('Amazon')
        loc('#customer-edit').click()
        assert loc('#customer-channel').input_value()=='Amazon'
        loc('#purchase-channel-options input[value=Amazon]').uncheck();loc('#purchase-channel-options input[value=Shopify]').check();loc('#customer-profile-save').click()
        channel('Shopify、Amazon');select('case03');channel('—');select(TID)
        channel('Shopify、Amazon');summary('2026-11-18 14:32:06')
        print('PASS same purchase channel in view and edit, four exact report values, independent service failure, blank skip, distinct report channels retained, manual save/reopen',flush=True)
        assert not errors,errors
        print('PASS verified production contract on mock transport; full original time shown inline; missing environment cannot display a device time',flush=True)
        print('PASS same-message late result and wrong case-sensitive binding discarded after a manual change',flush=True)
        fx.gmail.update_review_draft.assert_not_called();fx.gmail.send_review_snapshot.assert_not_called()
        print('PASS late prior response cannot populate a different message',flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);p.add_argument('--attachment-reading',choices=['high','low','unscored'],default='high');args=p.parse_args();out=args.output
    out.mkdir(parents=True,exist_ok=True);run(out,args.attachment_reading)
