"""Two independent browser sessions, real application routes, synthetic Meta transport."""
import argparse
import os
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect
from browser_fixture import synthetic_page
from test_meta_messaging import MetaConnection

p=argparse.ArgumentParser()
p.add_argument('--output', type=Path, required=True)
out=p.parse_args().output.resolve()
out.mkdir(exist_ok=True, parents=True)
root=Path(__file__).resolve().parents[1]
html=(root/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
shim=(root/'tests/workbench_ui_fixture.js').read_text().replace('</script',r'<\/script')
html=html.replace('<script nonce="__NONCE__">','<script>const transport=window.fetch.bind(window);'+shim+'</script><script>',1)
html=html.replace('\ninit();',"""\nfixtureBoot();
const fixtureFetch=window.fetch;
window.fetch=(path,opt)=>String(path).startsWith('/review/social/')?transport(path,opt):fixtureFetch(path,opt);
""")
with ExitStack() as stack:
    fx=MetaConnection()
    fx.setUp()
    stack.callback(fx.doCleanups)
    stack.enter_context(patch.dict(os.environ,META_PAGE_TOKEN_FILE=os.environ['META_VERIFY_TOKEN_FILE'],
                                   META_GRAPH_VERSION='v27.0',META_FACEBOOK_TEST_PEERS='peer',META_INSTAGRAM_TEST_PEERS='peer'))
    sender=stack.enter_context(patch('app.social_inbox.graph_send',side_effect=('mid-'+str(i) for i in range(20))))
    a=stack.enter_context(synthetic_page(out))
    b_context=a.context.browser.new_context(service_workers='block')
    stack.callback(b_context.close)
    b=b_context.new_page()
    held=[]
    hold=False
    def endpoint(route,actor):
        req=route.request
        path=urlsplit(req.url)
        if path.hostname!='synthetic.invalid':
            return route.abort()
        if path.path=='/workbench':
            return route.fulfill(body=html.replace('demo-user',actor),content_type='text/html')
        if path.path=='/review/social/facebook/changes':
            return route.fulfill(status=503,json={'detail':'fixture uses explicit refresh'})
        if not path.path.startswith('/review/social/'):
            return route.abort()
        assert req.headers['x-workbench-actor']==actor
        def finish():
            fx.user.update(id=actor,role='staff')
            result=fx.client.request(req.method,path.path+'?'+path.query,json=req.post_data_json if req.post_data else None,
                                     headers={'x-workbench-actor':actor})
            route.fulfill(status=result.status_code,json=result.json())
        if hold and actor=='staff-b' and path.path.endswith('/reply'):
            held.append(finish)
        else:
            finish()
    def actor_route(actor):
        def handle(route):
            return endpoint(route,actor)
        return handle
    for page,actor in ((a,'staff-a'),(b,'staff-b')):
        page.route('**/*',actor_route(actor))
        page.goto('http://synthetic.invalid/workbench')
        page.wait_for_function("id=>status.user?.id===id",arg=actor)
    for channel,kind,asset in [('facebook','page','page1'),('instagram','instagram','ig1')]:
        fx.deliver(kind,asset,peer='peer',mid='in-'+kind,stamp=int(time.time()*1000)-2000)
        for page in (a,b):
            folder = page.locator('[data-tab="'+channel+'-history"]')
            if not folder.is_visible():
                page.locator('#'+channel+'-entry').click()
            page.locator('[data-tab="'+channel+'-history"]').click()
            page.locator('#social-editor').fill('original-'+('A' if page==a else 'B'))
        start=sender.call_count
        a.locator('#social-send').click()
        expect(a.locator('#social-editor')).to_have_value('')
        b.locator('#social-send').click()
        expect(b.locator('#social-reread')).to_be_visible()
        expect(b.locator('#social-editor')).to_have_value('original-B')
        assert sender.call_count==start+1
        b.locator('#social-reread').click()
        expect(b.locator('.social-message.out')).to_contain_text(['original-A'])
        b.locator('#social-send').click()
        expect(b.locator('#social-editor')).to_have_value('')
        assert sender.call_count==start+2
        # Both have opened the newer timeline. Delay B between successful preview and final claim.
        for page in (a,b):
            page.locator('#social-refresh').click()
            page.locator('#social-editor').fill('concurrent-'+('A' if page==a else 'B'))
        hold=True
        b.locator('#social-send').click()
        b.wait_for_function("JSON.parse(localStorage.getItem(socialKey(socialThread))).attempt===true")
        a.locator('#social-send').click()
        expect(a.locator('#social-editor')).to_have_value('')
        hold=False
        assert len(held)==1
        held.pop()()
        expect(b.locator('#social-reread')).to_be_visible()
        expect(b.locator('#social-editor')).to_have_value('concurrent-B')
        assert sender.call_count==start+3
        print(channel,'stale draft retained; reviewed follow-up sent; concurrent second claim rejected',flush=True)
