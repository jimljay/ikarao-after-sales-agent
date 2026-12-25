"""Chrome regression for the real phone routes, with isolated stores and synthetic Zoom media."""
import argparse
import io
import json
import os
import tempfile
import time
import wave
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.responses import Response
from playwright.sync_api import expect

from app import review_routes
from browser_fixture import synthetic_page
from test_unified_inbox import UnifiedInbox
from test_zoom_phone import ZoomPhoneEvents

parser = argparse.ArgumentParser()
parser.add_argument('--output',type=Path,required=True)
out = parser.parse_args().output.resolve()
out.mkdir(parents=True,exist_ok=True)
root = Path(__file__).resolve().parents[1]
if (root/'.env').exists():
    raise RuntimeError('Use an isolated checkout')
html = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
stream = io.BytesIO()
with wave.open(stream,'wb') as wav:
    wav.setparams((1,2,8000,0,'NONE',''))
    wav.writeframes(bytes(32000))
transcript = 'My Break X2. SN: BKX2A2401000123\ncall.fixture@example.com\nSupport: support@ikarao.com\n' + '\n'.join(f'第 {i+1} 段：合成通话文字稿，用于验证滚动和原样展示。' for i in range(70))
decisions={}
def media(record, kind, byte_range=None, *, member_token=None):
    if member_token is not None:
        assert member_token=='fixture-personal'
        assert record[kind+'_file']=='personal-r1' or record[kind+'_file'].startswith('sample-')
    if record[kind+'_file']=='personal-r1' and decisions.get(kind)==403:
        from fastapi import HTTPException
        raise HTTPException(403,('录音' if kind=='audio' else '文字稿')+'本人访问受限。')
    return {'text':transcript} if kind=='transcript' else Response(stream.getvalue(),media_type='audio/wav')

with ExitStack() as stack:
    f=UnifiedInbox()
    f.setUp()
    stack.callback(f.doCleanups)
    stack.callback(f.tearDown)
    box,other=f.boxes()
    f.seed(box,'synthetic-case',1797300000000)
    stack.enter_context(patch.dict(os.environ,COMPANY_SN_LOOKUP_CONFIG=json.dumps({
        'environment':'production','url':'https://admin-api.ikarao.com/sysDevice/list','mailbox_ids':[box['id']]})))
    stack.enter_context(patch('app.company_device_lookup.fetch',return_value={
        'status':'found','first_activated_at':'2025-06-02 08:16:07'}))
    directory=f.admin.get('/review/mailboxes').json()
    uid=next(u['id'] for u in review_routes.users().users() if u['role']=='admin')
    zoom=ZoomPhoneEvents()
    zoom.setUp()
    stack.callback(zoom.doCleanups)
    stack.enter_context(patch.dict(os.environ,ZOOM_PHONE_REVIEWER_IDS=uid))
    stack.enter_context(patch('app.zoom_phone_media.get_media',side_effect=media))
    from app import zoom_personal_media as pm, zoom_user_history as uh
    from app.zoom_phone import channel_target
    tmp=Path(stack.enter_context(tempfile.TemporaryDirectory()))
    stack.enter_context(patch.object(pm,'GRANT',tmp/'short-lived-session'))
    target=channel_target()
    now=time.time()
    pm.set_session(target,'fixture-personal',' '.join((pm.HISTORY,pm.AUDIO,pm.TEXT)),now+3600,now)
    history_rows=[]
    for n in range(28):
        row=dict(id='sample-'+str(n),call_id='call-'+str(n),duration=2,
                 caller_number=f'+1 (415) 555-01{n:02}',date_time=f'2026-12-15T01:{n:02}:00Z')
        row.update(owner=dict(type='user',id=target[2],extension_number=802),recording_type='Automatic',
                   call_element_id='leg-'+row['id'],download_url='https://zoom.us/recording/download/'+row['id'])
        history_rows.append(dict(key='zoom_history_'+row['id'],recording_id=row['id'],call_id=row['call_id'],
                                 call_element_id=row['call_element_id'],metadata_only=True,result='已接',
                                 caller_number=row['caller_number'],date_time=row['date_time']))
        assert zoom.notification(**row).status_code==204
        assert zoom.notification('phone.recording_transcript_completed',
                                 transcript_download_url='https://zoom.us/v2/phone/recording_transcript/download/fixture-'+str(n),**row).status_code==204
    zoom.store._atomic(uh.key(target),lambda _:(dict(rows=history_rows,synced_at=now),None))
    assert f.staff.get('/review/phone-sync').status_code==403
    boot = "status.user="+json.dumps({'id':uid,'role':'admin','name':'测试客服'})+";mailboxDirectory="+json.dumps(directory)+";showAccountIdentity(status.user);changeTab('calls');"
    html=html.replace('\ninit();','\n'+boot)
    pool=stack.enter_context(ThreadPoolExecutor(1))
    page=stack.enter_context(synthetic_page(out, viewport={'width':1440,'height':670},locale='zh-CN'))
    errors=[]
    traffic=[]
    page.on('pageerror',lambda e:errors.append(str(e)))
    def intercept(route):
        req=route.request
        u=urlsplit(req.url)
        if u.netloc!='fixture.test':
            errors.append('external request');return route.abort()
        if u.path=='/workbench':
            return route.fulfill(body=html,content_type='text/html')
        if not (u.path.startswith(('/review/phone-sync','/review/phone-case/')) or u.path=='/review/mailbox'):
            errors.append(u.path);return route.abort()
        headers={k:v for k,v in req.headers.items() if k.startswith('x-mailbox-') or k=='x-workbench-actor'}
        opts={'headers':headers}
        if req.method=='PUT':opts['json']=req.post_data_json
        r=pool.submit(f.admin.request,req.method,u.path+'?'+u.query,**opts).result(timeout=5)
        traffic.append((req.method,u.path,r.status_code))
        return route.fulfill(status=r.status_code,body=r.content,content_type=r.headers['content-type'])
    page.route('**/*',intercept)
    page.goto('https://fixture.test/workbench')
    loc=page.locator
    rows=loc('#phone-list button')
    expect(rows).to_have_count(28)
    expect(loc('#phone-transcript')).to_have_text(transcript)
    for group in ('facebook','instagram'):
        loc('#'+group+'-entry').click()
    facts=loc('#phone-recognition')
    expect(facts.locator('.rec-fields')).to_contain_text('BKX2A2401000123')
    expect(facts.locator('.rec-fields')).to_contain_text('2025-06-02 08:16:07')
    expect(facts.locator('.rec-fields')).to_contain_text('call.fixture@example.com')
    expect(facts.locator('.rec-fields')).not_to_contain_text('support@ikarao.com')
    page.screenshot(path=out/'desktop-1440x670.png')
    loc('#phone-case-mailbox').select_option(box['id'])
    expect(loc('#phone-case-note')).to_be_enabled()
    for w,h in [(1440,670),(1280,440),(390,640)]:
        page.set_viewport_size({'width':w,'height':h})
        if w==390 and loc('#phone-back').is_visible():loc('#phone-back').click()
        loc('#phone-list').hover();page.mouse.wheel(0,4200)
        page.wait_for_function("let n=document.getElementById('phone-list');n.scrollHeight-n.clientHeight-n.scrollTop<2")
        rows.last.click()
        expect(rows.last).to_have_attribute('aria-pressed','true')
        expect(loc('#phone-transcript')).to_have_text(transcript)
        expect(loc('#phone-detail-title')).to_have_text('+1 (415) 555-0100')
        expect(facts.locator('.rec-fields')).to_contain_text('Break X2')
        expect(facts.locator('.rec-fields')).not_to_contain_text('+1 (415) 555-0100')
        expect(facts.locator('.rec-fields')).not_to_contain_text('—')
        for _ in range(12):
            text=loc('#phone-transcript-scroll')
            text.hover()
            page.mouse.wheel(0,800)
            page.wait_for_timeout(100)
            if text.evaluate('n=>n.scrollHeight-n.clientHeight-n.scrollTop<2'):
                break
        assert text.evaluate('n=>n.scrollHeight-n.clientHeight-n.scrollTop<2'), text.evaluate('n=>[n.clientHeight,n.scrollHeight,n.scrollTop,n.getBoundingClientRect().toJSON()]')
        if w==1280:
            loc('.rail').hover();page.mouse.wheel(0,2100)
            page.wait_for_function("let n=document.querySelector('.rail');n.scrollTop>0 && n.scrollHeight-n.clientHeight-n.scrollTop<2")
        if loc('#phone-case-body').is_hidden():loc('#phone-case-toggle').click()
        expect(loc('#phone-case-save')).to_be_enabled()
        loc('#phone-case-note').fill('本窗口合成记录')
        save=loc('#phone-case-save').bounding_box()
        assert save['y']>=0 and save['y']+save['height']<=h+1,(w,h,save)
        if w==1280:page.screenshot(path=out/'short-1280x440.png')
        if w==390:page.screenshot(path=out/'mobile-390x640.png')
    page.set_viewport_size({'width':1440,'height':670})
    rows.first.click();expect(loc('#phone-case-note')).to_have_value('')
    rows.last.click();expect(loc('#phone-case-note')).to_have_value('本窗口合成记录')
    page.evaluate("document.getElementById('phone-audio').play()")
    page.wait_for_function("document.getElementById('phone-audio').currentTime>0")
    loc('#phone-refresh').click()
    expect(rows.last).to_have_attribute('aria-pressed','true')
    expect(loc('#phone-case-note')).to_have_value('本窗口合成记录')
    loc('#phone-case-query').fill('Ticket synthetic-case');loc('#phone-case-search').click()
    loc('#phone-case-results').select_option('synthetic-case')
    loc('#phone-case-save').click()
    expect(loc('#phone-case-state')).to_have_text('已保存跟进。')
    key=rows.last.get_attribute('data-key')
    case='/review/phone-case/'+key
    assert f.admin.get(case,headers=f.h(box)).json()['note']=='本窗口合成记录'
    assert f.admin.get(case,headers=f.h(other)).json()['note']==''
    assert f.staff.get(case,headers=f.h(box)).status_code==403
    assert not errors,errors
    facts.locator('[data-sources]').click()
    expect(facts.locator('#call-rec-evidence')).to_contain_text('+1 (415) 555-0100')
    facts.locator('[data-edit]').click()
    expect(facts.locator('[data-field="phone"]')).to_have_value('+1 (415) 555-0100')
    facts.locator('[data-field="callback_phone"]').fill('+1 (415) 555-0187')
    facts.locator('[data-field="product"]').fill('Shell S3')
    facts.locator('form button').last.click()
    expect(facts.locator('.rec-fields')).to_contain_text('Shell S3')
    expect(facts.locator('.rec-fields')).to_contain_text('+1 (415) 555-0187')
    expect(loc('#phone-case-note')).to_have_value('本窗口合成记录')
    rows.first.click();expect(facts.locator('.rec-fields')).not_to_contain_text('Shell S3')
    rows.last.click();expect(facts.locator('.rec-fields')).to_contain_text('Shell S3')
    assert sum(m=='PUT' and '/phone-case/' in p for m,p,s in traffic)==1
    print('PASS: real phone permissions, call and mailbox isolation, media playback, transcript scrolling, list refresh, draft restoration, search and one explicit save at 1440x670, 1280x440 and 390x640.')

    # A new missed call arrives through the same status route as the recordings.
    from app import zoom_user_history as uh
    from app.zoom_phone import channel_target
    import time
    now=time.time()
    stamp=uh.utc(uh.datetime.fromtimestamp(now-60,uh.timezone.utc))
    missed=dict(direction='inbound',callee_ext_number=802,callee_ext_type='user',callee_email='cs@ikarao.com',
                call_element_id='unique-missed',call_id='incoming-missed',result='no_answer',
                start_time=stamp,caller_did_number='5550199')
    assert uh.reconcile(lambda *args:{'call_elements':[missed]},zoom.store,channel_target(),now)==1
    before=len(traffic)
    page.evaluate('readPhoneStatus(true)')
    expect(rows).to_have_count(29)
    expect(loc('#phone-case-note')).to_have_value('本窗口合成记录')
    rows.first.click()
    expect(rows.first).to_contain_text('未接')
    expect(loc('#phone-recording-state')).to_have_text('无可用录音')
    expect(loc('#phone-audio')).to_be_hidden()
    expect(loc('#phone-case')).to_be_hidden()
    expect(loc('#phone-transcript')).to_have_text('尚未匹配到这通来电的录音，暂无文字稿。')
    for state, expected in [
        ('录音受限','工作台未取得这通来电的文字稿访问许可。'),
        ('录音尚未就绪','已收到录音编号，暂未取得对应的录音或文字稿。'),
    ]:
        page.evaluate('state=>showPhoneRecord({...phoneListSnapshot[0],media_state:state,transcript_state:null})',state)
        expect(loc('#phone-transcript')).to_have_text(expected)
        expect(loc('#phone-audio')).to_be_hidden()
    assert not any('zoom_history_' in path for _,path,_ in traffic[before:])
    print('PASS: metadata-only call automatically joins existing list; selection and follow-up retained, zero media requests.')

    # A previously restricted call is opened through user-level content reads.
    pm.set_session(target,'fixture-personal',' '.join((pm.HISTORY,pm.AUDIO,pm.TEXT)),now+300,now)
    answered={**missed,'call_element_id':'e-personal','call_id':'c-personal','result':'answered',
              'recording_id':'personal-r1','callee_user_id':target[2],'recording_type':'Automatic','start_time':uh.utc(uh.datetime.fromtimestamp(now-15,uh.timezone.utc))}
    again=time.time()
    assert uh.reconcile(lambda *_:{'call_elements':[missed,answered]},zoom.store,target,again)==1
    def detail(client,access,row,owner,rid):
        assert access=='fixture-personal' and rid=='personal-r1' and owner==target
        return dict(state='check_on_open',audio=rid,transcript=rid)
    stack.enter_context(patch.object(pm,'check_detail',side_effect=detail))
    pm.review_details(None,zoom.store,target,pm.session(target,again),again)
    page.evaluate('readPhoneStatus(true)')
    expect(rows).to_have_count(30)
    rows.first.click()
    expect(loc('#phone-transcript')).to_have_text(transcript)
    page.evaluate("document.getElementById('phone-audio').play()")
    page.wait_for_function("document.getElementById('phone-audio').currentTime>0")
    expect(loc('#phone-case')).to_be_hidden()
    assert any('zoom_history_' in p and p.endswith('/transcript') and status==200 for _,p,status in traffic)
    assert any('zoom_history_' in p and p.endswith('/audio') and status==200 for _,p,status in traffic)
    assert not errors,errors
    print('PASS: real staff page reads synthetic personal transcript and plays member audio without opening other features.')

    # Re-open the same selected row under independent synthetic Zoom decisions.
    decisions.update(transcript=403)
    rows.first.click()
    expect(loc('#phone-transcript')).to_contain_text('受限')
    page.evaluate("document.getElementById('phone-audio').play()")
    page.wait_for_function("document.getElementById('phone-audio').currentTime>0")
    print('PASS: audio plays when the transcript is denied.')

    def reset_fixture_review():
        zoom.store._atomic(uh.key(target)+':media',lambda _:(dict(rows={}),None))
        pm.review_details(None,zoom.store,target,pm.session(target,time.time()),time.time())
    decisions.clear()
    decisions.update(audio=403)
    reset_fixture_review()
    page.evaluate('readPhoneStatus(true)')
    rows.first.click()
    expect(loc('#phone-transcript')).to_have_text(transcript)
    page.evaluate("document.getElementById('phone-audio').play().catch(()=>{})")
    expect(loc('#phone-recording-state')).to_contain_text('受限')
    expect(loc('#phone-transcript')).to_have_text(transcript)
    print('PASS: denied playback leaves the independent transcript readable.')

    pm.set_session(target,'fixture-personal',pm.HISTORY+' '+pm.TEXT,time.time()+300,time.time())
    reset_fixture_review()
    before=len(traffic)
    page.evaluate('readPhoneStatus(true)')
    rows.first.click()
    expect(loc('#phone-audio')).to_be_hidden()
    expect(loc('#phone-transcript')).to_have_text(transcript)
    assert not any(path.endswith('/audio') for _,path,_ in traffic[before:])
    print('PASS: transcript-only grant reads text with no player or audio request.')
