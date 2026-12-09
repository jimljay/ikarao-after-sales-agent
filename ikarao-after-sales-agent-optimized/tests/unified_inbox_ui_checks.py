"""Offline Chrome with the real unified directory and mirror API, and simulated Gmail details."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

from browser_fixture import synthetic_page
from test_unified_inbox import UnifiedInbox
from app.mail_archive import CUTOFF_MS

args=argparse.ArgumentParser()
args.add_argument('--output',required=True)
out=Path(args.parse_args().output).resolve()
out.mkdir(parents=True,exist_ok=True)
root=Path(__file__).resolve().parents[1]
if (root/'.env').exists():
    raise RuntimeError('Run in an isolated checkout without .env')
nonce='dW5pZmllZA=='
html=(root/'app/static/workbench.html').read_text().replace('__NONCE__',nonce).replace(
    '/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
csp=f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' data:"
with ExitStack() as stack:
    fixture=UnifiedInbox()
    fixture.setUp()
    stack.callback(fixture.doCleanups)
    stack.callback(fixture.tearDown)
    primary,second=fixture.boxes()
    fixture.change(channel='Shopify',reply_language='en')
    second=fixture.second
    for box,n in [(primary,1),(second,2)]:
        fixture.seed(box,'collision',CUTOFF_MS+n,agent=n==1)
        fixture.seed(box,'old',CUTOFF_MS-100)
    fixture.seed(primary,'next',CUTOFF_MS)
    pool=stack.enter_context(ThreadPoolExecutor(1))
    page=stack.enter_context(synthetic_page(out,viewport={'width':1440,'height':900},locale='zh-CN'))
    page.set_default_timeout(8000)
    errors=[]
    traffic=[]
    prepare_languages=[]
    rewrite_languages=[]
    held=[]
    hold=False
    actor=fixture.admin
    page.on('pageerror',lambda e:errors.append(str(e)))
    def intercept(route):
        req=route.request
        url=urlsplit(req.url)
        path=url.path
        if url.netloc!='fixture.test' or path.endswith('/send'):
            errors.append('Unexpected outbound call '+path)
            return route.abort()
        if path=='/workbench':
            return route.fulfill(body=html,content_type='text/html',headers={'Content-Security-Policy':csp})
        key=req.headers.get('x-mailbox-id')
        traffic.append((req.method,path,key))
        if path in ('/review/mailboxes','/review/mailboxes/unified'):
            assert key is None
            reply=pool.submit(actor.get,path+('?'+url.query if url.query else '')).result(timeout=5)
            return route.fulfill(status=reply.status_code,json=reply.json())
        box=next((b for b in (primary,second) if b['id']==key),None)
        if not box or req.headers.get('x-mailbox-revision')!=str(box['revision']):
            errors.append('Missing explicit mailbox binding for '+path)
            return route.abort()
        name='Alex' if key==primary['id'] else 'Jamie'
        if path=='/review/status':
            value=dict(user=dict(id='agent',name='测试客服',role='admin'),mailbox=box['email'],send_enabled=True)
        elif path=='/review/settings':
            value=dict(personal=dict(signature='',revision=1),company=dict(tracking_default=True))
        elif path=='/review/channels':
            value=dict(channels=[dict(id='official',mailbox=box['email'],available=True,can_compose=True,can_send=True)])
        elif path=='/review/automation':
            value=dict(enabled=False,ready=True)
        elif path.endswith('/prepare-reply'):
            prepare_languages.append(req.post_data_json.get('reply_language'))
            tid=path.split('/')[-2]
            who=name.lower()+'@example.test'
            value=dict(status='ready',draft=dict(id='same-draft',thread_id=tid,revision='r1',thread_revision='t1',
                customer_language='nl' if box['id']==second['id'] else 'en',target_reply_language='en',
                latest_customer_message_id='incoming',subject='Re: Ticket '+tid,to=who,body='Hello '+name,
                turns=[dict(id='incoming',role='customer',sender=who,body='Question from '+name)]))
            if hold and key==primary['id']:
                held.append((route,value))
                return
        elif path.endswith('/rewrite-jobs'):
            rewrite_languages.append((key,req.post_data_json['reply_language']))
            value=dict(id='language-demo',status='queued')
        elif path=='/review/rewrite-jobs/language-demo':
            language=rewrite_languages[-1][1]
            value=dict(status='complete',result=dict(body='Synthetic rewrite',customer_language='nl',
                target_reply_language='nl' if language=='auto' else language))
        elif path.endswith('/customer-profile'):
            value=dict(email=name.lower()+'@example.test',profile=dict(fields={},revision=1,purchases=[]),inquiry=dict(models=['Break X1']))
        elif path.endswith('/composer'):
            value=dict(uploads=[],tracking=False)
        elif path.endswith('/staged-uploads'):
            value={'items':[]}
        elif path.endswith('/presence'):
            value={'busy':False}
        elif path.endswith('/prepare-send'):
            payload=req.post_data_json
            value=dict(mailbox=box['email'],token='mock-preview',draft=dict(id='same-draft',thread_id='collision',
              to=name.lower()+'@example.test',subject='Ticket collision',body=payload['body'],cc='',bcc=''))
        elif path.startswith('/review/send-previews/') and req.method=='DELETE':
            value={}
        elif path.endswith('/mailbox/visible'):
            value={'items':[dict(thread_id=tid,has_agent_draft=key==primary['id'],latest_customer_message_id='incoming',reply_state='pending') for tid in req.post_data_json['thread_ids']]}
        elif path.startswith('/review/mailbox/export-count'):
            value=dict(status='ready',threads=1,messages=1)
        else:
            errors.append('Unexpected route '+path)
            return route.abort()
        return route.fulfill(json=value)
    page.route('**/*',intercept)
    page.goto('https://fixture.test/workbench')
    def until(check):
        for _ in range(140):
            if page.evaluate(check):return
            page.wait_for_timeout(30)
        raise AssertionError((check,errors,traffic[-8:],page.inner_text('#list-state'),page.inner_text('#toast')))
    def row(i):
        return page.locator('#draft-list .draft').nth(i)
    def sender(box):
        assert box['email'] in page.inner_text('#reply-from') and page.is_visible('#reply-from-row')
    until("document.querySelector('#editor').value==='Hello Jamie'")
    sender(second)
    choice=page.locator('#reply-language')
    assert choice.input_value()=='auto', 'Mailbox default leaked into reply selector: '+choice.input_value()
    assert page.inner_text('#reply-language-auto')=='跟随客户 · 荷兰语'
    assert prepare_languages[-1]=='auto', prepare_languages
    assert page.input_value('#editor')=='Hello Jamie'
    page.screenshot(path=out/'follow-customer.png')
    page.locator('.rewrite-tools').screenshot(path=out/'follow-control.png')
    for language in ('auto','de'):
        if language!='auto':
            choice.select_option(language)
        page.click('#rewrite')
        page.locator('#rewrite-preview').wait_for()
        assert rewrite_languages[-1]==(second['id'],language), rewrite_languages
        page.click('#rewrite-keep')
    assert page.input_value('#editor')=='Hello Jamie'
    assert page.locator('.device-identifiers dt').all_text_contents()==['SN','购买渠道']
    assert page.locator('.device-identifiers dd').last.inner_text()=='—'
    assert page.locator('#draft-list [data-id="collision"]').count()==2
    assert row(0).locator('.mail-source').inner_text()=='Shopify'
    assert row(1).locator('.mail-source').inner_text()=='官网邮箱'
    assert row(0).locator('.tag').inner_text()=='未回复'
    assert row(1).locator('.tag').inner_text()=='有草稿'
    assert row(0).bounding_box()['height']==112
    page.screenshot(path=out/'mixed.png')
    print('PASS Real aggregate API, newest selects second inbox, duplicate IDs, unchanged 112px cards')
    hold=True
    row(1).click()
    until("document.querySelector('#reply-from').textContent.includes("+repr(primary['email'])+")")
    assert choice.input_value()=='auto'
    row(0).click()
    until("document.querySelector('#editor').value==='Hello Jamie'")
    assert choice.input_value()=='auto' and page.inner_text('#reply-language-auto')=='跟随客户 · 荷兰语'
    for route,value in held:
        route.fulfill(json=value)
    assert held
    page.wait_for_timeout(150)
    sender(second)
    assert page.input_value('#editor')=='Hello Jamie'
    hold=False
    row(1).click()
    until("document.querySelector('#editor').value==='Hello Alex'")
    sender(primary)
    page.fill('#editor','Manually reviewed for Alex')
    row(0).click()
    assert page.input_value('#editor')=='Manually reviewed for Alex'
    sender(primary)
    page.click('#send')
    page.wait_for_selector('#confirmation')
    assert page.inner_text('#confirm-from')==primary['email']
    assert 'alex@example.test' in page.inner_text('#confirm-recipient')
    page.click('#cancel')
    print('PASS Late reply cannot replace other account, unsaved body protected, reviewed From and To bound')
    page.click('#new-mail')
    page.select_option('#write-channel',second['id'])
    assert page.input_value('#write-language')=='en'
    page.fill('#write-body','Separate outgoing note')
    page.click('#write-close')
    page.fill('#editor','Hello Alex')
    page.select_option('#mail-source-filter',second['id'])
    until("document.querySelectorAll('#draft-list .draft').length===1 && document.querySelector('#editor').value==='Hello Jamie'")
    sender(second)
    page.click('#new-mail')
    assert page.input_value('#write-channel')==second['id'] and page.input_value('#write-body')=='Separate outgoing note'
    page.click('#write-close')
    page.click('[data-filter="ready"]')
    until("!document.querySelector('#draft-list .draft') && document.querySelector('#list-state').textContent.includes('已同步')")
    page.click('[data-filter="attention"]')
    until("document.querySelectorAll('#draft-list .draft').length===1")
    print('PASS Source plus draft filters, empty mirror count explanation, independent new composer retained')
    page.click('[data-tab="archive"]')
    until("document.querySelector('#history-export-count').textContent.includes('可导出')")
    assert ('GET','/review/mailbox/export-count',second['id']) in traffic
    page.select_option('#mail-source-filter','all')
    until("document.querySelector('#history-export-count').textContent.includes('选择一个来源')")
    assert not errors,errors
    assert not any(p.endswith('/send') for _,p,_ in traffic)
    print('PASS Archive export pins explicit source. Zero deliveries or browser errors')
    page.goto('https://fixture.test/workbench?inbox=default')
    until("document.querySelector('#editor').value==='Hello Jamie'")
    assert page.input_value('#mail-source-filter')=='all'
    # Same channel title is allowed. Keep both real mailboxes distinguishable in the same line.
    pool.submit(fixture.change,channel=primary['channel']).result()
    second=fixture.second
    page.reload()
    until("document.querySelector('#editor').value==='Hello Jamie'")
    assert row(0).locator('.mail-source').inner_text()==second['email']
    assert row(1).locator('.mail-source').inner_text()==primary['email']
    assert second['email'] in page.locator('#mail-source-filter').inner_text()
    page.select_option('#mail-source-filter',second['id'])
    until("document.querySelectorAll('#draft-list .draft').length===1 && document.querySelector('#editor').value==='Hello Jamie'")
    page.reload()
    until("document.querySelector('#editor').value==='Hello Jamie'")
    assert page.input_value('#mail-source-filter')==second['id']
    page.set_viewport_size(dict(width=390,height=844))
    assert page.evaluate('document.documentElement.scrollWidth<=390')
    print('PASS Old inbox bookmark opens mixed list. Explicit filter survives reload. Duplicate labels and narrow layout')
    # Real session authorization change, fully synthetic directory and temporary storage.
    actor=fixture.staff
    pool.submit(fixture.change,member_ids=[]).result()
    second=fixture.second
    page.evaluate('async()=>{await refreshDirectory();await load(false,true)}')
    assert page.input_value('#editor')=='' and not page.is_visible('#reply-from-row') and page.is_disabled('#send')
    page.select_option('#mail-source-filter','all')
    until("document.querySelectorAll('#draft-list .draft').length===2")
    assert not page.input_value('#editor')
    assert not errors,errors
    print('PASS Revoked selection clears reply and sender, no automatic replacement')
