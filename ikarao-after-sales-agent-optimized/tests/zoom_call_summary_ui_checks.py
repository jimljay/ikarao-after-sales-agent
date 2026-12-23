"""Chrome checks for Zoom summaries through the real workbench and local routes."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch
from urllib.parse import urlsplit
import wave

from fastapi import HTTPException
from fastapi.responses import Response
from playwright.sync_api import expect

from app import review_routes, zoom_call_summary, zoom_phone, zoom_phone_media
from app import zoom_personal_media as personal, zoom_user_history
from browser_fixture import synthetic_page
from test_unified_inbox import UnifiedInbox
from test_zoom_call_summary import FixtureModel, TRANSCRIPT
from test_zoom_phone import ZoomPhoneEvents

parser = argparse.ArgumentParser()
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
out = args.output.resolve()
out.mkdir(parents=True, exist_ok=True)
root = Path(__file__).resolve().parents[1]
if (root/'.env').exists():
    raise RuntimeError('Use an isolated checkout')
source = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text())

wav = io.BytesIO()
with wave.open(wav, 'wb') as handle:
    handle.setparams((1, 2, 8000, 0, 'NONE', ''))
    handle.writeframes(bytes(2 * 8000 * 24))

with ExitStack() as stack:
    inbox = UnifiedInbox()
    inbox.setUp()
    stack.callback(inbox.doCleanups)
    stack.callback(inbox.tearDown)
    inbox.boxes()
    directory = inbox.admin.get('/review/mailboxes').json()
    reviewer = next(u['id'] for u in review_routes.users().users() if u['role'] == 'admin')
    fixtures = ZoomPhoneEvents()
    fixtures.setUp()
    stack.callback(fixtures.doCleanups)
    stack.enter_context(patch.dict(os.environ, ZOOM_PHONE_REVIEWER_IDS=reviewer,
                                   ZOOM_CALL_SUMMARY_ENABLED='true', ZOOM_PHONE_EXTENSION='802'))
    stack.enter_context(patch.object(zoom_call_summary, 'configured', return_value=True))
    home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    stack.enter_context(patch.object(personal, 'GRANT', home/'member-access'))
    target = zoom_phone.channel_target()

    def scopes(*grants):
        now = time.time()
        personal.set_session(target, 'summary-test-member', ' '.join((personal.HISTORY, *grants)),
                             now+220, now)

    scopes(personal.TEXT)
    rows = []
    for identifier, date, phone, outcome in (
        ('dec18', '2026-12-17T20:48:33Z', '+1 202-555-0111', '已接'),
        ('dec17', '2026-12-16T16:00:51Z', '+1 202-555-0112', '已接'),
        ('missed', '2026-12-16T15:03:00Z', '+1 202-555-0113', '未接'),
    ):
        rows.append(dict(key='zoom_history_'+identifier, call_id='call-'+identifier,
                         call_element_id='element-'+identifier,
                         recording_id='' if outcome=='未接' else 'recording-'+identifier,
                         caller_number=phone, date_time=date, result=outcome,
                         metadata_only=True, member_automatic=outcome=='已接'))
    fixtures.store._atomic(zoom_user_history.key(target),
                           lambda _: (dict(rows=rows, synced_at=time.time()), None))
    for row in rows[:2]:
        rid = row['recording_id']
        body = dict(id=rid, call_id=row['call_id'], call_element_id=row['call_element_id'],
                    caller_number=row['caller_number'], date_time=row['date_time'],
                    owner=dict(id=target[2],type='user',extension_number=802), recording_type='Automatic',
                    download_url='https://zoom.us/recording/download/'+rid)
        assert fixtures.notification(**body).status_code == 204
    key = zoom_phone.recording_key(target, rows[1]['recording_id'])
    fixtures.store._atomic(key, lambda old: ({**old,'restricted': True},None))

    permissions = {'dec18': {'transcript': 200, 'audio': 200}, 'dec17': {'transcript': 403, 'audio': 200}}
    media_calls = []
    transcript = '\n'.join(TRANSCRIPT)
    def media(record, kind, byte_range=None, *, member_token=None):
        assert member_token == 'summary-test-member'
        rid = record[kind+'_file']
        tag = rid.removeprefix('recording-')
        media_calls.append((kind, tag))
        if permissions[tag][kind] != 200:
            noun = '文字稿' if kind == 'transcript' else '录音'
            raise HTTPException(permissions[tag][kind], noun+'本人访问受限。')
        if kind == 'transcript':
            return {'text': transcript, 'cues': {'1': 1.5, '5': 16}}
        content = wav.getvalue()
        headers = {'accept-ranges':'bytes'}
        if byte_range:
            start,end = byte_range.removeprefix('bytes=').split('-',1)
            first,last = int(start), min(int(end) if end else len(content)-1,len(content)-1)
            headers['content-range'] = f'bytes {first}-{last}/{len(content)}'
            return Response(content[first:last+1], status_code=206, media_type='audio/wav', headers=headers)
        return Response(content, media_type='audio/wav', headers=headers)
    stack.enter_context(patch.object(zoom_phone_media, 'get_media', side_effect=media))
    model = FixtureModel()
    assert asyncio.run(zoom_call_summary.process(fixtures.store, None, target, model))
    assert not asyncio.run(zoom_call_summary.process(fixtures.store, None, target, model))
    assert model.calls == 1
    assert not any(kind=='audio' for kind,_ in media_calls)
    prepared = list(media_calls)
    boot = "status.user="+json.dumps({'id':reviewer,'role':'admin','name':'测试客服'})+";mailboxDirectory="+json.dumps(directory)+";showAccountIdentity(status.user);changeTab('calls');"
    html = source.replace('\ninit();','\n'+boot)
    pool = stack.enter_context(ThreadPoolExecutor(1))
    page = stack.enter_context(synthetic_page(out, viewport={'width':1440,'height':778},
                                              locale='zh-CN', timezone_id='Asia/Shanghai'))
    errors = []
    traffic = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    def handle(route):
        request = route.request
        part = urlsplit(request.url)
        if part.netloc != 'fixture.test':
            errors.append('external request')
            return route.abort()
        if part.path == '/workbench':
            return route.fulfill(body=html, content_type='text/html')
        if request.method != 'GET' or not (part.path.startswith(('/review/phone-sync','/review/phone-case/')) or part.path=='/review/mailbox'):
            errors.append(request.method+' '+part.path)
            return route.abort()
        headers = {k:v for k,v in request.headers.items() if k.startswith('x-mailbox-') or k in {'x-workbench-actor','range'}}
        reply = pool.submit(inbox.admin.get, part.path+'?'+part.query, headers=headers).result(timeout=5)
        traffic.append((part.path, reply.status_code))
        return route.fulfill(status=reply.status_code, body=reply.content, headers=reply.headers)
    page.route('**/*', handle)
    page.goto('https://fixture.test/workbench')
    loc = page.locator
    calls = loc('#phone-list button')
    content = loc('#phone-summary-content')
    expect(calls).to_have_count(3)
    expect(content).to_contain_text('希望解决 Shell S2 电量不增长的问题。')
    expect(content).to_contain_text('Eastern time')
    expect(content).to_contain_text('口述邮箱 · 待核对')
    expect(content).to_contain_text('来电号码 · +1 202-555-0111')
    expect(content).to_contain_text('口述回拨号 · +1 202-555-0146')
    assert loc('#phone-transcript').text_content() == transcript
    expect(loc('#phone-audio')).to_be_hidden()
    expect(content.locator('[data-phone-seek]')).to_have_count(0)
    content.get_by_role('button',name='原句 · 第 1 行',exact=True).first.click()
    expect(loc('[data-source-line="1"]')).to_have_class('phone-source-focus')
    page.screenshot(path=out/'802-12-18-transcript-only.png')

    calls.nth(1).click()
    expect(loc('#phone-summary-status')).to_have_text('文字稿访问受限')
    expect(loc('#phone-transcript')).to_contain_text('本人访问受限')
    expect(content).to_be_empty()
    page.screenshot(path=out/'802-12-17-restricted.png')
    calls.nth(2).click()
    expect(loc('#phone-summary-status')).to_have_text('无可用录音或留言')
    expect(content).to_be_empty()

    scopes(personal.AUDIO)
    loc('#phone-refresh').click()
    expect(calls).to_have_count(3)
    calls.nth(1).click()
    expect(loc('#phone-audio')).to_be_visible()
    expect(loc('#phone-summary-status')).to_have_text('文字稿访问受限')
    expect(content).to_be_empty()
    loc('#phone-audio').evaluate('audio => {audio.load()}')
    page.wait_for_function("document.querySelector('#phone-audio').readyState >= 1")
    assert any(path.endswith('/audio') and status in (200,206) for path,status in traffic)
    page.screenshot(path=out/'802-audio-only.png')

    scopes(personal.AUDIO, personal.TEXT)
    loc('#phone-refresh').click()
    expect(calls).to_have_count(3)
    calls.first.click()
    expect(content).to_contain_text('希望解决')
    expect(content.locator('[data-phone-seek]').first).to_be_hidden()
    loc('#phone-audio').evaluate('audio => {audio.load()}')
    seek = content.locator('[data-phone-seek]').first
    expect(seek).to_be_visible()
    seek.click()
    page.wait_for_function("Math.abs(document.querySelector('#phone-audio').currentTime-1.5)<0.25")

    page.set_viewport_size({'width':1280,'height':600})
    page.screenshot(path=out/'802-1280-ready.png')
    page.set_viewport_size({'width':390,'height':640})
    expect(loc('#phone-back')).to_be_visible()
    expect(content).to_be_visible()
    page.screenshot(path=out/'802-390-ready.png')
    page.set_viewport_size({'width':1440,'height':778})
    page.reload()
    expect(calls).to_have_count(3)
    expect(content).to_contain_text('希望解决')

    scopes(personal.AUDIO)
    loc('#phone-refresh').click()
    expect(loc('#phone-summary-status')).to_have_text('文字稿访问受限')
    expect(content).to_be_empty()
    expect(loc('#phone-transcript')).not_to_contain_text('My Shell S2')
    denied = inbox.admin.get('/review/phone-sync/zoom_history_dec18/transcript')
    assert denied.status_code==403 and '希望解决' not in denied.text
    assert inbox.staff.get('/review/phone-sync/zoom_history_dec18/transcript').status_code==403
    assert model.calls==1
    assert [call for call in media_calls if call[0]=='transcript']==prepared
    assert fixtures.store.get(key)['restricted']
    assert not errors, errors
    (out/'browser-results.json').write_text(json.dumps(
        {'browser':'Chrome', 'generated':model.calls, 'background_zoom_text_reads':len(prepared),
         'foreground_zoom_text_reads':0, 'requests':traffic, 'script_errors':errors},
        ensure_ascii=False, indent=2)+'\n')
