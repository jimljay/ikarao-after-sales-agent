"""Offline Chrome checks for operational alerts. No mail or external requests."""
import argparse
import time
from pathlib import Path
from urllib.parse import urlsplit

from browser_fixture import synthetic_page

parser=argparse.ArgumentParser()
parser.add_argument('--output',required=True)
out=Path(parser.parse_args().output).resolve()
out.mkdir(exist_ok=True,parents=True)
root=Path(__file__).resolve().parents[1]/'app/static'
nonce='b2ZmbGluZQ=='
html=(root/'workbench.html').read_text().replace('/*__FEATURES__*/',(root/'workbench_features.js').read_text()).replace('__NONCE__',nonce)
url='https://fixture.test/workbench?inbox=default'
csp=f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' data: blob:"
errors=[]
attempts=[]
health_reads=[]
admin=True
configured=False
fail_check=False
fail_read=False
m=dict(id='default',email='support@example.test',enabled=True,available=True,status='connected',revision=0,
       sender_name='',channel='Gmail',default_signature='',member_ids=None,reply_language='auto',auto_draft=False)
h=dict(last_success=time.time()-480,sync_enabled=True,sync_error=None,can_retry=False,ai_paused=False)

cloud_draft={'revision':'1','body':'Thank you for your message.'}

def intercept(route):
    req=route.request
    uri=urlsplit(req.url)
    path=uri.path
    if uri.netloc!='fixture.test' or path.endswith('/send'):
        errors.append('Unexpected request '+path)
        return route.abort()
    if path=='/workbench':
        return route.fulfill(body=html,content_type='text/html',headers={'Content-Security-Policy':csp})
    if path=='/review/mailboxes':
        return route.fulfill(json=dict(mailboxes=[m] if admin or m['available'] else [],selected_id=m['id'] if m['available'] else None,
                                       admin=admin,oauth_configured=configured))
    if path=='/review/mailboxes/stability/status':
        assert admin
        return route.fulfill(json={'mailboxes':[dict(id='default',sync=h)]})
    if path=='/review/mailboxes/default/recheck':
        assert admin and req.method=='POST' and req.post_data_json=={'revision':m['revision']}
        attempts.append('check')
        if fail_check:
            return route.fulfill(status=503,json={'detail':'暂时不能核实原邮箱，原状态不变。'})
        m.update(available=True,auth_state='connected',status='connected',revision=m['revision']+1)
        return route.fulfill(json={'ok':True,'revision':m['revision']})
    if path=='/review/users':
        assert admin
        return route.fulfill(json={'users':[]})
    if path!='/review/profile':
        assert req.headers.get('x-mailbox-id')=='default' and req.headers.get('x-mailbox-revision')==str(m['revision'])
    if path in ('/review/status','/review/profile'):
        result=dict(mailbox=m['email'],user=dict(id='admin-demo' if admin else 'staff-demo',role='admin' if admin else 'staff',name='测试客服'),send_enabled=m['available'])
    elif path=='/review/settings':
        result=dict(personal=dict(signature='',revision=0),company=dict(tracking_default=False))
    elif path=='/review/channels':
        result=dict(ai_available=True,channels=[dict(id='official',mailbox=m['email'],available=True,can_send=True,can_compose=True)])
    elif path=='/review/automation':
        assert req.method=='GET'
        health_reads.append(path)
        if fail_read:
            return route.fulfill(status=503,json={'detail':'服务暂不可用'})
        result=dict(ready=True,enabled=False,health=h)
    elif path=='/review/sync-retry':
        assert req.method=='POST' and h['can_retry']
        attempts.append('sync')
        h.update(sync_error=None,last_success=time.time(),can_retry=False)
        result=dict(updated=True,health=h)
    elif path=='/review/mailbox':
        result=dict(sync=dict(error=h['sync_error'],last_success=h['last_success']),threads=[dict(id='a',thread_id='a',latest_customer_message_id='m',subject='Connecting a second microphone',
             customer='customer@example.test',reply_state='pending',has_agent_draft=True)],total=1,next_page_token='')
    elif path=='/review/threads/a':
        turn=dict(id='m',sender='customer@example.test',body='Can I use two microphones together on my Break X1?')
        result=dict(mailbox_id=req.headers.get('x-mailbox-id'),thread_id='a',latest_customer_message_id='m',
                    selected_message_id='m',selected_message=turn,turns=[turn],reply_state='pending')
    elif path.endswith('/prepare-reply') or (path=='/review/drafts/d' and req.method in ('GET','PUT')):
        if req.method=='PUT':
            change=req.post_data_json
            if change['revision']!=cloud_draft['revision']:
                return route.fulfill(status=409,json={'detail':'草稿已修改，请核对。'})
            cloud_draft.update(body=change['body'],revision=str(int(cloud_draft['revision'])+1))
        draft=dict(id='d',thread_id='a',**cloud_draft,thread_revision='r',latest_customer_message_id='m',
            to='customer@example.test',subject='Connecting a second microphone',
            turns=[dict(id='m',sender='customer@example.test',body='Can I use two microphones together on my Break X1?')])
        result=dict(status='ready',draft=draft) if path.endswith('/prepare-reply') else draft
    elif path.endswith('/customer-profile'):
        result=dict(email='customer@example.test',profile=dict(fields={},revision=1,purchases=[]),inquiry=dict(models=['Break X1']))
    elif path.endswith('/composer'):
        result=dict(uploads=[],tracking=False)
    elif path.endswith('/staged-uploads'):
        result=dict(items=[])
    elif path.endswith('/presence'):
        result=dict(busy=False)
    else:
        errors.append('Unexpected path '+path)
        return route.abort()
    return route.fulfill(json=result)


with synthetic_page(out,viewport={'width':1440,'height':900},locale='zh-CN') as page:
    page.set_default_timeout(15000)
    page.route('**/*',intercept)
    page.on('pageerror',lambda e:errors.append(str(e)))
    click=page.click
    visible=page.is_visible
    text=page.inner_text
    def shot(name):
        page.screenshot(path=out/(name+'.png'))
    def refresh():
        page.evaluate('refreshAutomation()')
    def until(condition):
        for _ in range(180):
            if page.evaluate(condition):
                return
            page.wait_for_timeout(40)
        raise AssertionError((condition,errors))
    def go():
        page.goto(url)
        until("document.querySelector('#auto-status').textContent!=='检查中'")
        if m['available']:
            until("selected?.id==='d'&&document.querySelector('#auto-status').textContent==='运行正常'")
            assert page.input_value('#editor')==cloud_draft['body']
    go()
    assert not visible('#health-strip')
    h.update(sync_error='retries_exhausted',can_retry=True)
    page.evaluate('refreshBackground()')
    assert visible('#health-strip') and '已连续重试 3 次' in text('#health-strip')
    assert visible('#health-action') and not attempts
    h.update(sync_error=None,older_error=True,older_paused=True)
    page.evaluate('refreshBackground()')
    assert visible('#health-strip') and '历史邮件补同步已暂停' in text('#health-strip')
    h.update(older_error=False,older_paused=False)
    h.update(sync_error='gmail_rate_limited',can_retry=False,next_sync=time.time()+60)
    page.evaluate('refreshBackground()')
    assert visible('#health-strip') and '同步异常' in text('#list-state') and not visible('#health-action')
    h.update(sync_error=None,last_success=time.time())
    page.evaluate("$('refresh').onclick()")
    assert not visible('#health-strip') and '同步异常' not in text('#list-state')
    h.update(sync_error='gmail_rate_limited')
    page.evaluate('refreshBackground()')
    page.fill('#editor','Unsaved on limited mailbox')
    assert '同步异常' in text('#list-state')
    before=len(health_reads)
    h.update(sync_error=None,last_success=time.time())
    page.evaluate('Promise.all([refreshAutomation(),refreshAutomation()])')
    assert len(health_reads)==before+1 and not attempts
    assert not visible('#health-strip') and '同步异常' not in text('#list-state')
    assert page.input_value('#editor')=='Unsaved on limited mailbox'
    page.fill('#editor','Thank you for your message.')
    print('PASS manual and background health recovery, shared status check, no forced sync or draft loss')
    shot('normal')
    click('#auto-status')
    assert '已关闭' in text('#health-ai')
    click('#health-automation')
    assert visible('#automation-dialog')
    click('#close-auto')
    print('PASS Normal state collapsed, automation settings preserved')
    draft='Thanks for reaching out. Here are the steps I would suggest.'
    page.fill('#editor',draft)
    h.update(sync_error='sync_failed',can_retry=True)
    refresh()
    assert visible('#health-strip') and '上次同步成功' in text('#health-last')
    shot('sync')
    click('#health-details')
    assert visible('#health-manage') and '同步异常' in text('#health-sync')
    shot('details')
    click('#health-close')
    page.set_viewport_size(dict(width=390,height=844))
    assert page.evaluate("document.querySelector('#health-strip').scrollWidth<=390 && document.querySelector('#health-action').getBoundingClientRect().right<=390")
    shot('mobile')
    click('#health-action')
    page.wait_for_selector('#health-strip',state='hidden')
    assert attempts==['sync'] and page.input_value('#editor')==draft
    print('PASS Mobile retry refreshes only selected mailbox and keeps typed response')
    page.set_viewport_size(dict(width=1440,height=900))
    for issue in ('storage_low','gmail_rate_limited','unavailable'):
        h.update(sync_error=issue,can_retry=False)
        refresh()
        assert visible('#health-strip') and not visible('#health-action')
    fail_read=True
    refresh()
    assert '状态更新失败' in text('#health-title')
    fail_read=False
    h.update(sync_error=None,ai_paused=True)
    click('#health-action')
    until("document.querySelector('#health-action').textContent==='手写回复'")
    shot('ai')
    click('#health-action')
    assert page.evaluate("document.activeElement.id==='editor'") and page.input_value('#editor')==draft
    print('PASS No retry when blocked, failure recovery and AI manual focus')
    h.update(ai_paused=False)
    m.update(status='reauth_required',auth_state='temporary',available=False)
    page.evaluate('refreshDirectory()')
    assert text('#health-action')=='重新检测连接'
    fail_check=True
    click('#health-action')
    until("document.querySelector('#toast').textContent.includes('原状态不变')")
    assert visible('#health-strip')
    fail_check=False
    click('#health-action')
    page.wait_for_selector('#health-strip',state='hidden')
    assert page.input_value('#editor')==draft and attempts==['sync','check','check']
    print('PASS Read-only connection check fails safely then recovers without losing text')
    m.update(status='reauth_required',auth_state='revoked',available=False)
    go()
    assert text('#health-action')=='重新检测连接'
    shot('reconnect')
    click('#health-details')
    until("document.querySelector('#health-time').textContent.includes(':')")
    click('#health-close')
    configured=True
    go()
    assert text('#health-action')=='重新授权'
    click('#health-action')
    page.wait_for_selector('#mb-authorize')
    assert visible('#mb-recheck') and not page.is_disabled('#mb-authorize')
    print('PASS Auth action respects configuration and opens original mailbox only')
    admin=False
    go()
    click('#health-details')
    assert not visible('#health-manage') and not visible('#health-panel-action') and not visible('#health-automation')
    assert '管理员' in text('#health-impact')
    m.update(status='connected',auth_state='connected',available=True)
    go()
    click('#auto-status')
    assert not visible('#health-manage')
    click('#health-automation')
    page.wait_for_selector('#automation-dialog[open]')
    assert page.is_disabled('#auto-enabled') and not visible('#save-auto')
    assert not errors,errors
    print('PASS Staff controls, zero unhandled errors or external operations')
