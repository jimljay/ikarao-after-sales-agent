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
        assert [name.strip() for name in order] == ["邮箱", "社交私信", "来电"], order
        for group in ("mail", "social"):
            assert page.locator(f"#{group}-entry + #{group}-folders").count() == 1
    check_navigation()

    nav = lambda name: loc('[data-tab="'+name+'"]')
    mail_value = page.evaluate("() => {const e=$('editor');e.value='Local unsaved fixture';return e.value}")
    for selector in ['#mail-entry', '#social-entry', '#mail-entry']:
        loc(selector).click()
    assert not traffic and page.evaluate("$('editor').value") == mail_value
    expect(loc('#social-folders button')).to_have_count(3)
    expect(loc('#mail-folders button')).to_have_count(3)
    nav('social-pending').click()
    expect(loc('#social-status')).to_contain_text('暂无已收录')
    expect(loc('#social-review')).to_be_disabled()
    stamp = int(time.time()*1000)-10000
    with patch.dict(os.environ, META_PAGE_ID='', META_INSTAGRAM_ID=''):
        loc('#social-refresh').click()
        expect(loc('#social-status')).to_contain_text('Facebook 未配置')
        expect(loc('#social-status')).to_contain_text('IG 未配置')
    for kind, asset, ms in [('page','page1',stamp), ('instagram','ig1',stamp+1000)]:
        assert fx.deliver(kind, asset, peer='fixture-contact', mid=kind+'-in', stamp=ms).status_code == 200
    loc('#social-refresh').click()
    cards = loc('.social-row')
    expect(cards.locator('small')).to_have_text(['IG','Facebook'])
    expect(loc('#social-sender')).to_contain_text('IG')
    editor = loc('#social-editor')
    editor.fill('Instagram only')
    loc('#social-entry').click()
    expect(editor).to_have_value('Instagram only')
    loc('#social-entry').click()
    delay = cards.nth(1).get_attribute('data-social-id')
    cards.nth(1).click()
    page.wait_for_function("document.querySelector('#social-editor').disabled")
    cards.first.click()
    expect(editor).to_have_value('Instagram only')
    assert held
    route, response = held.pop()
    delay = None
    route.fulfill(status=response.status_code, json=response.json())
    expect(loc('#social-sender')).to_contain_text('IG')
    expect(editor).to_have_value('Instagram only')
    loc('#social-review').click()
    expect(loc('#social-target')).to_have_text('IG → fixture-contact')
    expect(loc('#social-final-text')).to_have_text('Instagram only')
    loc('#social-cancel').click()
    sender.assert_not_called()
    cards.nth(1).click()
    expect(loc('#social-sender')).to_contain_text('Facebook')
    expect(editor).to_have_value('')
    editor.fill('Facebook only')
    loc('#social-review').click()
    expect(loc('#social-target')).to_have_text('Facebook → fixture-contact')
    loc('#social-send').click()
    expect(cards).to_have_count(1)
    expect(editor).to_have_value('Instagram only')
    assert sender.call_count == 1 and sender.call_args.args[0]['channel'] == 'facebook'
    nav('social-replied').click()
    expect(loc('.social-message.out')).to_contain_text('Facebook only')
    expect(editor).to_have_value('')
    nav('social-history').click()
    expect(cards).to_have_count(2)
    expect(loc('#social-status')).to_contain_text('已收录')
    loc('#social-review').wait_for(state='visible')
    # Capture before mobile navigation, once the normal confirmation toast has faded.
    expect(loc('#toast')).to_be_hidden(timeout=10000)
    group_icon = loc('#social-entry svg').first.bounding_box()
    arrow = loc('#social-entry svg').last.bounding_box()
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
    page.evaluate("document.querySelector('#social-view').dataset.pane='list'")
    cards.filter(has_text='IG').click()
    expect(loc('#social-messages')).to_be_visible()
    loc('[data-social-pane="draft"]').click()
    expect(editor).to_have_value('Instagram only')
    page.screenshot(path=out/'mobile.png')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Mobile overflow'
    # A timeout after delivery is uncertain. Reopening cannot offer a second delivery.
    sender.side_effect = httpx.ReadTimeout('isolated transport')
    loc('#social-review').click()
    loc('#social-send').click()
    expect(loc('#social-review-note')).to_contain_text('待核实')
    loc('#social-cancel').click()
    expect(loc('#social-review')).to_be_disabled()
    loc('[data-social-pane="thread"]').click()
    loc('[data-social-pane="list"]').click()
    cards.filter(has_text='IG').click()
    loc('[data-social-pane="draft"]').click()
    expect(editor).to_have_value('Instagram only')
    expect(loc('#social-review')).to_be_disabled()
    assert sender.call_count == 2
    assert not errors, errors
    print('PASS: independent navigation, mixed inbox, empty state, actor binding, delayed detail, isolated drafts, '
          'original-channel preview and cancel, confirmed delivery with mocked Graph, replied/history, mobile layout.')
