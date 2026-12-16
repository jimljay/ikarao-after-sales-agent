"""Offline Chrome against actual social routes; only the final Meta delivery is simulated."""
import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect

from browser_fixture import synthetic_page
from test_meta_messaging import MetaConnection

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True, type=Path)
out = parser.parse_args().output.resolve()
out.mkdir(parents=True, exist_ok=True)
if (root / '.env').exists():
    raise RuntimeError('Use an isolated checkout without .env')
fixture_script = (root / 'tests/workbench_ui_fixture.js').read_text()
html = (root / 'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root / 'app/static/workbench_features.js').read_text())
boot = """
fixtureBoot();
const fixtureFetch = window.fetch;
window.fetch = (path, options) => String(path).startsWith('/review/social/') ?
  localFetch(path, options) : fixtureFetch(path, options);
"""
html = html.replace('<script nonce="__NONCE__">', '<script nonce="__NONCE__">const localFetch=window.fetch.bind(window);\n'
                    + fixture_script.replace('</script', r'<\/script') + '\n</script><script nonce="__NONCE__">', 1).replace('\ninit();', boot)
with ExitStack() as stack:
    fx = MetaConnection()
    fx.setUp()
    stack.callback(fx.doCleanups)
    fx.user.update(id='demo-user', role='admin')
    sender = stack.enter_context(patch('app.social_inbox.graph_send', return_value='fixture-receipt'))
    stack.enter_context(patch.dict(os.environ, META_PAGE_TOKEN_FILE=os.environ['META_VERIFY_TOKEN_FILE'],
                                  META_GRAPH_VERSION='v27.0', META_FACEBOOK_TEST_PEERS='fixture-contact',
                                  META_INSTAGRAM_TEST_PEERS='fixture-contact'))
    pool = stack.enter_context(ThreadPoolExecutor(1))
    page = stack.enter_context(synthetic_page(out, viewport={'width': 1440, 'height': 900}, locale='zh-CN'))
    errors, traffic, held = [], [], []
    delay = None
    page.on('pageerror', lambda e: errors.append(str(e)))
    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc == 'fixture.test' and url.path == '/workbench':
            return route.fulfill(content_type='text/html', body=html)
        if url.netloc != 'fixture.test' or not url.path.startswith('/review/social/'):
            errors.append('Unexpected request ' + url.path)
            return route.abort()
        assert req.headers.get('x-workbench-actor') == fx.user['id']
        assert 'x-mailbox-id' not in req.headers
        traffic.append((req.method, url.path))
        opts = {'headers': {'x-workbench-actor': fx.user['id']}}
        if req.post_data:
            opts['json'] = req.post_data_json
        response = pool.submit(fx.client.request, req.method, url.path + '?' + url.query, **opts).result(timeout=10)
        if delay and url.path.endswith(delay) and not held:
            held.append((route, response))
            return
        return route.fulfill(status=response.status_code, json=response.json())
    page.route('**/*', serve)
    page.goto('https://fixture.test/workbench')
    page.wait_for_function("status.user?.id==='demo-user'")
    loc = page.locator
    def check_navigation():
        order = page.locator(".rail .channel-nav").all_text_contents()
        assert [name.strip() for name in order] == ["邮箱", "Facebook", "IG", "来电"], order
        for group in ("mail", "facebook", "instagram"):
            assert page.locator(f"#{group}-entry + #{group}-folders").count() == 1
    check_navigation()
    peer='100020003333'
    for name,username,verified,label in [
        ('Jimmy Example','fixture.handle',True,'@fixture.handle'),
        ('','@fixture.handle',True,'@fixture.handle'),
        (peer,'001234',True,'@001234'),
        ('',peer,True,'@'+peer),
        ('Old ID',peer,False,'IG 用户'),
        ('IG 用户 · '+peer,'',False,'IG 用户'),
        ('Jimmy Example','',False,'IG 用户'),
    ]:
        thread={'channel':'instagram','peer_id':peer,'peer_name':name,
                'peer_username':username,'peer_username_verified':verified}
        assert page.evaluate('thread=>socialContactLabel(thread)',thread)==label

    for name,verified,label in [
        ('李安 · Alex',True,'李安 · Alex'),
        ('Alex Example',False,'Facebook 用户'),
        (peer,True,'Facebook 用户'),
        ('…3333',True,'Facebook 用户'),
        ('',True,'Facebook 用户'),
    ]:
        thread={'channel':'facebook','peer_id':peer,'peer_name':name,'peer_name_verified':verified,
                'peer_username':'other.handle','peer_username_verified':True}
        assert page.evaluate('thread=>socialContactLabel(thread)',thread)==label

    nav = lambda name: loc('[data-tab="'+name+'"]')
    mail_value = page.evaluate("() => {const e=$('editor');e.value='Local unsaved fixture';return e.value}")
    for selector in ['#mail-entry', '#facebook-entry', '#instagram-entry', '#mail-entry']:
        loc(selector).click()
    assert not traffic and page.evaluate("$('editor').value") == mail_value
    for group in ('facebook','instagram'):
        expect(loc('#'+group+'-folders button')).to_have_text(['待回复','已回复','历史消息'])
    expect(loc('#mail-folders button')).to_have_count(3)
    for role in ('admin','staff'):
        fx.user['role']=role
        page.evaluate("role => status.user.role=role", role)
        for folder in ('pending','replied','history'):
            nav('instagram-'+folder).click()
            expect(loc('#social-status')).to_contain_text('暂无已收录')
            expect(loc('#social-ig-connect')).to_have_count(0)
            expect(loc('.social-list .social-head > *')).to_have_count(2)
            expect(loc('.social-list .social-head button')).to_have_text(['刷新'])
    assert not any(path.endswith('/instagram/connect') for _,path in traffic)
    fx.user['role']='admin'
    page.evaluate("status.user.role='admin'")
    nav('instagram-pending').click()
    expect(loc('#social-status')).to_contain_text('暂无已收录')
    expect(loc('#social-send')).to_be_disabled()
    stamp = int(time.time()*1000)-10000
    with patch.dict(os.environ, META_PAGE_ID='', META_INSTAGRAM_ID=''):
        loc('#social-refresh').click()
        expect(loc('#social-status')).not_to_contain_text('Facebook')
        expect(loc('#social-status')).to_contain_text('IG 未配置')
    for kind, asset, ms in [('page','page1',stamp), ('instagram','ig1',stamp+1000)]:
        assert fx.deliver(kind, asset, peer='fixture-contact', mid=kind+'-in', stamp=ms).status_code == 200
    loc('#social-refresh').click()
    cards = loc('.social-row')
    expect(cards.locator('small')).to_have_text(['IG'])
    expect(loc('#social-sender')).to_contain_text('IG')
    editor = loc('#social-editor')
    editor.fill('Instagram only')
    loc('#instagram-entry').click()
    expect(editor).to_have_value('Instagram only')
    loc('#instagram-entry').click()
    nav('facebook-pending').click()
    expect(loc('#social-sender')).to_contain_text('Facebook')
    delay = cards.first.get_attribute('data-social-id')
    cards.first.click()
    page.wait_for_function("document.querySelector('#social-editor').disabled")
    nav('instagram-pending').click()
    expect(editor).to_have_value('Instagram only')
    assert held
    route, response = held.pop()
    delay = None
    route.fulfill(status=response.status_code, json=response.json())
    expect(loc('#social-sender')).to_contain_text('IG')
    expect(editor).to_have_value('Instagram only')
    expect(loc('#social-send')).to_have_text('发送')
    expect(loc('#social-confirm')).to_have_count(0)
    # A late preflight may never authorize another conversation.
    delay='/preview'
    loc('#social-send').click()
    expect(editor).to_be_disabled()
    nav('facebook-pending').click()
    expect(loc('#social-sender')).to_contain_text('Facebook')
    route,response=held.pop()
    delay=None
    route.fulfill(status=response.status_code,json=response.json())
    page.wait_for_function("socialInFlight.size===0")
    assert not any(path.endswith('/reply') for _,path in traffic)
    nav('instagram-pending').click()
    expect(editor).to_have_value('Instagram only')
    with patch.dict(os.environ,META_INSTAGRAM_TEST_PEERS='another-fixture'):
        loc('#social-send').click()
        expect(loc('#social-draft-state')).to_contain_text('只开放指定测试会话')
        expect(editor).to_have_value('Instagram only')
        expect(loc('#social-send')).to_be_enabled()
    from app.instagram_contacts import save_profile
    current_id=page.evaluate('socialThread.id')
    for contact,expected in [({'username':'example.handle'},'@example.handle'),
                             ({'name':'Jimmy Example','username':'new.example.handle'},'@new.example.handle'),
                             ({'username':'001234'},'@001234')]:
        assert save_profile(fx.db,'ig1','fixture-contact',{'id':'fixture-contact',**contact})
        loc('#social-refresh').click()
        expect(cards.locator('strong')).to_have_text(expected)
        expect(loc('#social-recipient')).to_have_text(expected+' · IG')
        expect(loc('#social-sender')).to_contain_text(expected)
        expect(editor).to_have_value('Instagram only')
        assert page.evaluate('[socialThread.id,socialThread.peer_id]')==[current_id,'fixture-contact']
    sender.assert_not_called()
    nav('facebook-pending').click()
    expect(loc('#social-sender')).to_contain_text('Facebook')
    expect(editor).to_have_value('')
    editor.fill('Facebook only')
    expect(loc('#social-sender')).to_contain_text('收件人 · Facebook 用户')
    fb_id=page.evaluate('socialThread.id')
    # Synthetic profile metadata enriched after the first read, on this thread's existing row.
    fx.db._atomic('social-thread:'+fb_id,lambda row:({**row,'peer_name':'Alex Example','peer_name_verified':True},None))
    loc('#social-refresh').click()
    expect(cards.locator('strong')).to_have_text('Alex Example')
    expect(loc('#social-recipient')).to_have_text('Alex Example · Facebook')
    expect(loc('#social-sender')).to_contain_text('收件人 · Alex Example')
    expect(loc('.social-message:not(.out) small').first).to_contain_text('Alex Example')
    expect(editor).to_have_value('Facebook only')
    assert page.evaluate('[socialThread.id,socialThread.peer_id]')==[fb_id,'fixture-contact']
    # Double activation during one send must use one preflight, one intent and one dispatch.
    before=len(traffic)
    delay='/reply'
    page.evaluate("() => {$('social-send').click();$('social-send').click()}")
    expect(editor).to_be_disabled()
    page.wait_for_function("JSON.parse(localStorage.getItem(socialKey(socialThread))).attempt===true")
    nav('instagram-pending').click()
    expect(editor).to_have_value('Instagram only')
    route,response=held.pop()
    delay=None
    route.fulfill(status=response.status_code,json=response.json())
    page.wait_for_function("socialInFlight.size===0")
    expect(editor).to_have_value('Instagram only')
    assert [path.rsplit('/',1)[-1] for method,path in traffic[before:] if method=='POST']==['preview','reply']
    assert sender.call_count==1 and sender.call_args.args[0]['channel']=='facebook'
    assert sender.call_args.args[0]['peer_id']=='fixture-contact' and sender.call_args.args[1]=='Facebook only'
    nav('facebook-pending').click()
    expect(cards).to_have_count(0)
    expect(loc('#social-status')).to_contain_text('暂无已收录')
    expect(editor).to_have_value('')
    nav('facebook-replied').click()
    expect(cards.locator('strong')).to_have_text('Alex Example')
    expect(loc('.social-message.out')).to_contain_text('品牌回复')
    expect(loc('.social-message.out')).to_contain_text('Facebook only')
    expect(editor).to_have_value('')
    nav('facebook-history').click()
    expect(cards.locator('small')).to_have_text(['Facebook'])
    expect(cards.locator('strong')).to_have_text('Alex Example')
    expect(loc('#social-status')).to_contain_text('已收录')
    loc('#social-send').wait_for(state='visible')
    # Capture before mobile navigation, once the normal confirmation toast has faded.
    expect(loc('#toast')).to_be_hidden(timeout=10000)
    group_icon = loc('#facebook-entry svg').first.bounding_box()
    arrow = loc('#facebook-entry svg').last.bounding_box()
    assert group_icon['x'] < arrow['x'] and abs(group_icon['y']-arrow['y']) < 6
    page.screenshot(path=out/'desktop.png')
    loc('#open-settings').click()
    loc('#to-social').click()
    expect(loc('#social-settings')).to_contain_text('已有回复回执')
    expect(loc('#social-settings')).to_contain_text('订阅状态待核实')
    loc('#settings-back').click()
    loc('#settings-back').click()
    page.set_viewport_size({'width':390,'height':844})
    check_navigation()
    nav('instagram-replied').click()
    expect(loc('#social-status')).to_contain_text('暂无已收录')
    nav('instagram-history').click()
    expect(cards.locator('small')).to_have_text(['IG'])
    cards.filter(has_text='IG').click()
    expect(loc('#social-messages')).to_be_visible()
    loc('[data-social-pane="draft"]').click()
    expect(editor).to_have_value('Instagram only')
    page.screenshot(path=out/'mobile.png')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Mobile overflow'
    # A timeout after delivery is uncertain. Reopening cannot offer a second delivery.
    sender.side_effect = httpx.ReadTimeout('isolated transport')
    loc('#social-send').click()
    expect(loc('#social-draft-state')).to_contain_text('待核实')
    expect(loc('#social-send')).to_be_disabled()
    loc('[data-social-pane="thread"]').click()
    loc('[data-social-pane="list"]').click()
    cards.filter(has_text='IG').click()
    loc('[data-social-pane="draft"]').click()
    expect(editor).to_have_value('Instagram only')
    expect(loc('#social-send')).to_be_disabled()
    assert sender.call_count == 2
    # More Facebook rows than fit on one page, interleaved with IG timestamps.
    from app.social_inbox import save_message
    for i in range(51):
        for kind,asset in [('page','page1'),('instagram','ig1')]:
            save_message(fx.db, dict(channel=kind,asset_id=asset,peer_id=f'fixture-{i}',direction='inbound',
                                     timestamp_ms=stamp-i-1,message_id=f'fixture-{kind}-{i}',text='分页测试'))
    nav('facebook-history').click()
    expect(cards).to_have_count(50)
    loc('#social-more').click()
    expect(cards).to_have_count(52)
    expect(loc('#social-more')).to_be_hidden()
    assert set(cards.locator('small').all_text_contents())=={'Facebook'}
    nav('instagram-pending').click()
    expect(cards).to_have_count(50)
    loc('#social-more').click()
    expect(cards).to_have_count(52)
    assert set(cards.locator('small').all_text_contents())=={'IG'}
    expect(loc('#social-more')).to_be_hidden()
    nav('facebook-replied').click()
    expect(cards.locator('small')).to_have_text(['Facebook'])
    expect(loc('#social-recipient')).to_contain_text('Facebook')
    assert not errors, errors
    print('PASS: independent navigation, separate Facebook/IG folders and real channel pagination, empty state, actor binding, delayed detail, isolated drafts, '
          'single-click original-channel delivery, duplicate click, stale preflight, delayed receipt, policy rejection, unknown delivery, replied/history, mobile layout.')
