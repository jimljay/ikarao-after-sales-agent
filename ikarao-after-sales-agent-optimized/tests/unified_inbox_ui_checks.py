"""Offline Chrome with the real unified directory and mirror API, and simulated Gmail details."""
import argparse
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from browser_fixture import synthetic_page, open_reply_options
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
        archive,view=fixture.seed(box,'collision',CUTOFF_MS+n*3_600_000,agent=n==1)
        view['turns'][0]['body']='The adapter is smoking.' if n==1 else 'Thank you, the issue is resolved.'
        archive.save(view,dict(latest_customer_message_id='incoming',reply_state='pending',subject=view['subject'],
                               has_agent_draft=n==1,customer='customer@example.test'),[])
        fixture.seed(box,'old',CUTOFF_MS-100)
    archive,empty=fixture.seed(primary,'next',CUTOFF_MS)
    empty['subject']=''
    archive.save(empty,dict(latest_customer_message_id='incoming',reply_state='pending',subject='',customer='customer@example.test'),[])
    pool=stack.enter_context(ThreadPoolExecutor(1))
    page=stack.enter_context(synthetic_page(out,viewport={'width':1440,'height':900},locale='zh-CN'))
    page.set_default_timeout(8000)
    errors=[]
    traffic=[]
    hold_priority=False
    held_priority=[]
    original_mode=None
    held_original=[]
    decision_error=None
    check_reminder=False
    decisions=[]
    held_order=[]
    delay_oldest=False
    visible_mid='incoming'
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
        if path in ('/review/mailboxes','/review/mailboxes/unified','/review/phone-sync'):
            assert key is None
            reply=pool.submit(actor.get,path+('?'+url.query if url.query else '')).result(timeout=5)
            if path.endswith('/unified') and delay_oldest and parse_qs(url.query).get('sort')==['oldest']:
                held_order.append((route,reply))
                return
            return route.fulfill(status=reply.status_code,json=reply.json())
        box=next((b for b in (primary,second) if b['id']==key),None)
        if not box or req.headers.get('x-mailbox-revision')!=str(box['revision']):
            errors.append('Missing explicit mailbox binding for '+path)
            return route.abort()
        name='Alex' if key==primary['id'] else 'Jamie'
        if path.endswith('/priority'):
            params=parse_qs(url.query)
            args=dict(headers=fixture.h(box),params={k:v[0] for k,v in params.items()})
            if req.method=='PUT':
                args['json']=req.post_data_json
            reply=pool.submit(actor.request,req.method,path,**args).result(timeout=5)
            if hold_priority and req.method=='GET' and key==second['id']:
                held_priority.append((route,reply))
                return
            return route.fulfill(status=reply.status_code,json=reply.json())
        if path.startswith('/review/history/'):
            return route.fulfill(json=dict(events=[]))
        if path=='/review/status':
            value=dict(user=dict(id='agent',name='测试客服',role='admin'),mailbox=box['email'],send_enabled=True)
        elif path=='/review/settings':
            value=dict(personal=dict(signature='',revision=1),company=dict(tracking_default=True))
        elif path=='/review/channels':
            value=dict(channels=[dict(id='official',mailbox=box['email'],available=True,can_compose=True,can_send=True)])
        elif path=='/review/automation':
            value=dict(enabled=False,ready=True)
        elif path.startswith('/review/threads/') and url.query and 'message_id' in parse_qs(url.query):
            assert parse_qs(url.query)['message_id']==['incoming']
            reply=pool.submit(actor.get,path+'?'+url.query,headers=fixture.h(box)).result(timeout=5)
            if original_mode=='hold' and key==primary['id']:
                held_original.append((route,reply))
                return
            if original_mode=='error' and key==primary['id']:
                return route.fulfill(status=503,json={'detail':'模拟读取失败'})
            return route.fulfill(status=reply.status_code,json=reply.json())
        elif path.endswith('/disposition'):
            decisions.append((key,path,req.post_data_json['action']))
            if decision_error:
                return route.fulfill(status=409,headers={'X-Reply-State':decision_error},json={'detail':'当前状态已变更'})
            reply=pool.submit(actor.put,path,headers=fixture.h(box),json=req.post_data_json).result(timeout=5)
            return route.fulfill(status=reply.status_code,json=reply.json())
        elif path.endswith('/prepare-reply'):
            assert req.post_data_json.get('message_id')=='incoming'
            prepare_languages.append(req.post_data_json.get('reply_language'))
            tid=path.split('/')[-2]
            if check_reminder and tid=='next':
                reply=pool.submit(actor.post,path,headers=fixture.h(box),json=req.post_data_json).result(timeout=5)
                assert reply.json()['reason']=='trailing_notification' and reply.json()['job_id'] is None
                return route.fulfill(status=reply.status_code,json=reply.json())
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
        elif path.startswith('/review/working-text/'):
            assert req.headers.get('x-workbench-actor')=='agent'
            args={'headers':fixture.h(box)}
            if req.post_data:
                args['json']=req.post_data_json
            reply=pool.submit(actor.request,req.method,path+('?'+url.query if url.query else ''),**args).result(timeout=5)
            return route.fulfill(status=reply.status_code,json=reply.json())
        elif path=='/review/drafts/same-draft' and req.method=='PUT':
            assert req.headers.get('x-workbench-actor')=='agent'
            body=req.post_data_json
            value=dict(id='same-draft',thread_id='collision',latest_customer_message_id='incoming',
                       revision='r1',thread_revision='t1',to=name.lower()+'@example.test',
                       customer_language='nl' if key==second['id'] else 'en',**{k:body[k] for k in ('body','cc','bcc')})
            return route.fulfill(json=value)
        elif path.endswith('/composer'):
            value=dict(uploads=[],tracking=False)
        elif path=='/review/drafts/same-draft/uploads' and req.method=='POST':
            value=dict(id='local-attachment',filename='mock.txt',size=4)
        elif path=='/review/uploads/local-attachment' and req.method=='DELETE':
            value={}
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
            value={'items':[dict(thread_id=tid,has_agent_draft=key==primary['id'],latest_customer_message_id=visible_mid,reply_state='pending') for tid in req.post_data_json['thread_ids']]}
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
    assert page.text_content('#reply-language-auto')=='跟随客户 · 荷兰语'
    assert prepare_languages[-1]=='auto', prepare_languages
    assert page.input_value('#editor')=='Hello Jamie'
    page.screenshot(path=out/'follow-customer.png')
    open_reply_options(page)
    page.locator('.rewrite-tools').screenshot(path=out/'follow-control.png')
    for language in ('auto','de'):
        if language!='auto':
            open_reply_options(page)
            choice.select_option(language)
        open_reply_options(page)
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
    time_sort=page.locator('#mail-sort')
    urgency=page.get_by_role('switch',name='紧急优先')
    newest=page.locator('#draft-list .draft').evaluate_all('(nodes)=>nodes.map(n=>n.dataset.key)')
    def ordering():
        until('!paging')
        return page.locator('#draft-list .draft').evaluate_all('(nodes)=>nodes.map(n=>n.dataset.key)')
    assert time_sort.inner_text()=='最新在前 ↓' and urgency.get_attribute('aria-checked')=='false'
    page.fill('#editor','Pending manual edit')
    page.set_input_files('#upload-input',dict(name='mock.txt',mimeType='text/plain',buffer=b'test'))
    attachment=page.locator('[data-upload-preview="local-attachment"]')
    attachment.wait_for()
    starts=len(prepare_languages)
    time_sort.click()
    assert ordering()==newest[::-1] and time_sort.inner_text()=='最早在前 ↑'
    page.screenshot(path=out/'time-oldest.png')
    time_sort.click()
    assert ordering()==newest and time_sort.inner_text()=='最新在前 ↓'
    page.screenshot(path=out/'time-newest.png')
    delay_oldest=True
    time_sort.click()
    for _ in range(70):
        if held_order:break
        page.wait_for_timeout(30)
    assert len(held_order)==1
    time_sort.click()
    assert ordering()==newest
    delay_oldest=False
    late,response=held_order.pop()
    late.fulfill(status=response.status_code,json=response.json())
    page.wait_for_timeout(80)
    assert ordering()==newest and time_sort.inner_text()=='最新在前 ↓'

    time_sort.click()
    urgency.click()
    assert ordering()[0]==newest[1] and row(0).locator('.business-priority').inner_text()=='优先级 5/5'
    assert row(0).locator('.mail-source').inner_text()=='官网邮箱'
    assert page.inner_text('#list-state').endswith('1 封待评分')
    assert page.locator('#draft-list .pending-score-label').count()==1
    assert page.locator('#draft-list .draft').last.locator('.business-priority').inner_text()=='待评分'
    assert urgency.get_attribute('aria-checked')=='true' and time_sort.inner_text()=='最早在前 ↑'
    page.screenshot(path=out/'priority-first.png')
    urgency.click()
    assert ordering()==newest[::-1]
    urgency.click()
    time_sort.click()
    assert ordering()==newest and urgency.get_attribute('aria-checked')=='false'
    assert len(prepare_languages)==starts and attachment.is_visible()
    assert page.input_value('#editor')=='Pending manual edit' and choice.input_value()=='de'
    sender(second)
    page.click('#show-details')
    page.locator('#priority-edit').wait_for()
    assert page.inner_text('#turn-priority-value')=='1/5'
    reason=page.inner_text('#priority-reason')
    assert reason and reason in row(0).locator('.business-priority').get_attribute('title')
    page.click('#priority-edit')
    page.select_option('#priority-choice','4')
    manual='约定回电已逾期 <需核对>'
    page.fill('#priority-note',manual)
    page.click('#priority-save')
    until("!paging&&document.getElementById('turn-priority-value').textContent==='4/5'")
    assert manual in page.inner_text('#priority-reason') and manual in row(0).locator('.business-priority').get_attribute('title')
    assert row(1).locator('.business-priority').inner_text()=='优先级 5/5'
    assert page.input_value('#editor')=='Pending manual edit' and attachment.is_visible()
    page.click('#priority-edit')
    path='/review/threads/collision/priority'
    revision=pool.submit(actor.get,path,headers=fixture.h(second),params={'message_id':'incoming'}).result().json()['priority_revision']
    changed=pool.submit(actor.put,path,headers=fixture.h(second),json=dict(message_id='incoming',revision=revision,priority=2,reason='客服已回电，当前为常规咨询。')).result()
    assert changed.status_code==200,changed.text
    page.fill('#priority-note','保留当前人工核对意见')
    page.click('#priority-save')
    page.locator('#priority-reload').wait_for()
    assert page.is_disabled('#priority-save') and page.input_value('#priority-note')=='保留当前人工核对意见'
    page.click('#priority-reload')
    until("document.getElementById('turn-priority-value').textContent==='2/5'&&!document.getElementById('priority-auto').disabled")
    page.click('#priority-auto')
    until("!paging&&document.getElementById('turn-priority-value').textContent==='1/5'")
    assert page.inner_text('#priority-reason')==reason and row(0).locator('.business-priority').inner_text()=='优先级 1/5'
    assert len(prepare_languages)==starts and page.input_value('#editor')=='Pending manual edit' and attachment.is_visible()
    page.click('#close-details')
    print('PASS Bound priority detail, shared score and reason, manual update, stale revision, restoration, editor and attachment protection')
    page.click('[data-upload-remove="local-attachment"]')
    attachment.wait_for(state='detached')
    page.fill('#editor','Hello Jamie')
    print('PASS Direct time toggle, global business priority, direction restored, same selection, unsaved draft and staged attachment')

    print('PASS Real aggregate API, newest selects second inbox, duplicate IDs, unchanged 112px cards')
    hold_priority=True
    page.click('#show-details')
    until("document.getElementById('priority-status').textContent.includes('核对')")
    for _ in range(100):
        if held_priority:break
        page.wait_for_timeout(20)
    assert held_priority
    hold_priority=False
    row(1).click()
    until("document.getElementById('turn-priority-value').textContent==='5/5'&&!document.getElementById('priority-edit').classList.contains('hidden')")
    assert '当前安全风险' in page.inner_text('#priority-context')
    late_priority,reply=held_priority.pop()
    late_priority.fulfill(status=reply.status_code,json=reply.json())
    page.wait_for_timeout(60)
    assert page.inner_text('#turn-priority-value')=='5/5' and page.inner_text('#priority-reason')!=reason
    page.click('#priority-edit')
    page.select_option('#priority-choice','3')
    page.fill('#priority-note','测试人工调整队列顺序')
    page.click('#priority-save')
    until("!paging&&document.getElementById('turn-priority-value').textContent==='3/5'")
    assert '当前安全风险' in page.inner_text('#priority-context') and '安全处置' in page.inner_text('#priority-context')
    page.click('#priority-edit');page.click('#priority-auto')
    until("!paging&&document.getElementById('turn-priority-value').textContent==='5/5'")
    page.click('#close-details')
    row(0).click()
    until("document.querySelector('#editor').value==='Hello Jamie'")
    print('PASS Late reply to priority detail cannot overwrite another mailbox with identical thread and message IDs')
    # A cached or freshly verified draft cannot authorize a disposition before the original is read.
    skip=page.locator('#skip-reply')
    original=page.locator('#thread-messages > article .email-body')
    original_mode='hold'
    row(1).click()
    until("document.querySelector('#editor').value==='Hello Alex'")
    assert skip.is_disabled() and '正在读取原邮件' in page.inner_text('#thread-messages')
    page.evaluate("document.getElementById('skip-reply').onclick()")
    assert not decisions and not page.is_visible('#cancel-skip')
    row(0).click()
    until("document.querySelector('#editor').value==='Hello Jamie'&&!document.querySelector('#skip-reply').disabled")
    assert original.inner_text()=='Thank you, the issue is resolved.'
    assert len(held_original)==1
    delayed,detail=held_original.pop()
    delayed.fulfill(status=detail.status_code,json=detail.json())
    page.wait_for_timeout(60)
    assert original.inner_text()=='Thank you, the issue is resolved.' and not decisions
    original_mode='error'
    row(1).click()
    until("document.querySelector('#editor').value==='Hello Alex'&&!!document.querySelector('#retry-original')")
    assert skip.is_disabled()
    page.fill('#editor','Retain manual review')
    page.set_input_files('#upload-input',dict(name='mock.txt',mimeType='text/plain',buffer=b'test'))
    attachment.wait_for()
    original_mode=None
    starts=len(prepare_languages)
    page.click('#retry-original')
    until("!document.querySelector('#skip-reply').disabled")
    assert original.inner_text()=='The adapter is smoking.' and len(prepare_languages)==starts
    assert page.input_value('#editor')=='Retain manual review' and attachment.is_visible()
    page.click('[data-upload-remove="local-attachment"]')
    attachment.wait_for(state='detached')
    page.fill('#editor','Hello Alex')
    for state,label in [('newer_customer_message','新的客户来信'),('already_replied','客服已回复')]:
        decision_error=state
        skip.click()
        page.get_by_role('button',name='确认不回复',exact=True).click()
        until("document.getElementById('skip-reply').disabled && document.getElementById('thread-messages').textContent.includes("+repr(label)+")")
        assert decisions[-1]==(primary['id'],'/review/threads/collision/messages/incoming/disposition','no_reply')
        assert original.inner_text()=='The adapter is smoking.' and page.input_value('#editor')=='Hello Alex'
        decision_error=None
        row(0).click()
        until("document.querySelector('#editor').value==='Hello Jamie'")
        if state=='newer_customer_message':
            row(1).click()
            until("document.querySelector('#editor').value==='Hello Alex'&&!document.querySelector('#skip-reply').disabled")
    assert len(decisions)==2
    print('PASS Exact original GET, held/failed original blocks disposition, same-target retry preserves text and upload, distinct newer/replied conflicts')
    archive,mixed=fixture.seed(primary,'next',CUTOFF_MS)
    mixed['turns'][0]['body']='Synthetic customer asks about a microphone cable.'
    mixed['turns'].append(dict(id='reminder',sender='reminders@mailsuite.com',body='Automatic tracking reminder.',received_ms=CUTOFF_MS+1))
    archive.save(mixed,dict(latest_customer_message_id='incoming',reply_state='pending',customer='customer@example.test'),[])
    check_reminder=True
    page.locator('#draft-list [data-id=next]').click()
    until("selected?.thread_id==='next'&&!selected.fromList&&!document.querySelector('#skip-reply').disabled")
    assert original.inner_text()=='Synthetic customer asks about a microphone cable.'
    assert 'Automatic tracking reminder.' in page.locator('.history-messages').text_content()
    skip.click()
    page.get_by_role('button',name='确认不回复',exact=True).click()
    until("!document.querySelector('#draft-list [data-id=next]')&&!!document.querySelector('.undo-disposition')")
    assert decisions[-1]==(primary['id'],'/review/threads/next/messages/incoming/disposition','no_reply')
    assert archive.search('no_reply')['total']==1
    page.locator('.undo-disposition').click()
    until("!!document.querySelector('#draft-list [data-id=next]')&&!paging")
    assert archive.search('no_reply')['total']==0 and decisions[-1][-1]=='undo'
    row(0).click()
    until("document.getElementById('editor').value==='Hello Jamie'")
    check_reminder=False
    print('PASS Actual scoped GET, paused prepare and disposition/undo bind the customer original preceding a tracking reminder')
    hold=True
    row(1).click()
    until("document.querySelector('#reply-from').textContent.includes("+repr(primary['email'])+")")
    assert choice.input_value()=='auto'
    row(0).click()
    until("document.querySelector('#editor').value==='Hello Jamie'")
    assert choice.input_value()=='auto' and page.text_content('#reply-language-auto')=='跟随客户 · 荷兰语'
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
    until("document.querySelector('#editor').value==='Hello Jamie'")
    sender(second)
    row(1).click()
    until("document.querySelector('#editor').value==='Manually reviewed for Alex' && !selected.localReply")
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
    starts=len(prepare_languages)
    for control in (time_sort,urgency,urgency,time_sort):
        control.click()
        assert len(ordering())==1 and page.input_value('#mail-source-filter')==second['id']
        assert page.locator('[data-filter="attention"]').evaluate("b=>b.classList.contains('active')")
    assert len(prepare_languages)==starts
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
    page.fill('#editor','Mobile draft stays with Jamie')
    page.set_input_files('#upload-input',dict(name='mock.txt',mimeType='text/plain',buffer=b'test'))
    attachment.wait_for()
    page.get_by_role('button',name='列表',exact=True).click()
    starts=len(prepare_languages)
    time_sort.click()
    assert len(ordering())==1 and page.input_value('#editor')=='Mobile draft stays with Jamie'
    assert page.locator('[data-upload-preview="local-attachment"]').count()==1
    assert time_sort.is_visible() and urgency.is_visible()
    for control in (time_sort,urgency):
        bounds=control.bounding_box()
        assert bounds and 0<=bounds['x']<=390-bounds['width']+1
    page.screenshot(path=out/'time-mobile.png')
    row(0).click()
    assert page.is_visible('#editor') and attachment.is_visible() and len(prepare_languages)==starts
    assert page.input_value('#editor')=='Mobile draft stays with Jamie'
    visible_mid='new-customer-turn'
    page.evaluate('()=>syncVisibleRows()')
    assert row(0).locator('.business-priority').text_content()=='待评分'
    assert page.input_value('#editor')=='Mobile draft stays with Jamie'
    print('PASS Mobile list return, time sort and re-open keep editor and staged file; new turn clears the old score')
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

    # Among equal scores the earlier explicit deadline wins, then the earliest
    # unanswered incoming, even when a newer nudge follows it.
    now=datetime.now(timezone.utc)
    stamp=int(now.timestamp()*1000)
    for tid,hours,age,first_age in [('soon',1,3,None),('follow',5,1,20),('original',5,9,None),('unknown',None,30,None)]:
        name='timing-'+tid
        at=stamp-age*60_000
        archive,view=fixture.seed(primary,name,at)
        iso=(now+timedelta(hours=hours or 0)).isoformat(timespec='minutes')
        view['turns'][0]['body']='I need help before '+iso+'.' if hours else 'Which cable do I need?'
        if first_age:
            view['turns'].insert(0,dict(id='first',received_ms=stamp-first_age*60_000,sender='customer@example.test',body='Can you check the order?'))
        archive.save(view,dict(latest_customer_message_id='incoming',reply_state='pending',subject=name,customer='customer@example.test'),[])
        res=pool.submit(actor.put,'/review/threads/'+name+'/priority',headers=fixture.h(primary),
            json=dict(message_id='incoming',revision='',priority=4,reason='按本轮资料人工确认优先级。')).result()
        assert res.status_code==200,res.text
    page.fill('#search','timing-')
    until("!paging&&rows.length===4")
    page.get_by_role('switch',name='紧急优先').click()
    until("!paging&&rows.map(r=>r.thread_id).join(',')==='timing-soon,timing-follow,timing-original,timing-unknown'")
    assert page.locator('#draft-list .business-priority').all_text_contents()==['优先级 4/5']*4
    assert not errors,errors
    print('PASS Equal scores across four real mirror rows sort by deadline, uninterrupted wait, and missing deadline last')

    cases={
        'triage-return': 'I ordered a Shell S3 Pro. The box says Shell S3. Should I keep it or return it?',
        'triage-compare': 'Before I buy, what is the difference between the Shell S3 and Shell S3 Pro?',
        'triage-closed': 'Thank you, the issue is resolved.',
    }
    for tid,body in cases.items():
        archive,view=fixture.seed(primary,tid,stamp)
        view['turns'][0]['body']=body
        archive.save(view,dict(latest_customer_message_id='incoming',reply_state='pending',
                               subject=view['subject'],customer='customer@example.test'),[])
    page.fill('#search','triage-')
    until("!paging && rows.length===3 && rows.every(r=>r.thread_id.startsWith('triage-'))")
    for index,(tid,score) in enumerate(zip(cases,(4,2,1))):
        card=row(index)
        assert card.get_attribute('data-id')==tid
        assert card.locator('.business-priority').inner_text()==f'优先级 {score}/5'
        result=pool.submit(actor.get,f'/review/threads/{tid}/priority',headers=fixture.h(primary),
                           params={'message_id':'incoming'}).result()
        assert result.status_code==200 and result.json()['business_priority']==score
    assert not errors,errors
    print('PASS Return decision, presale comparison and resolved issue show the expected scores in priority order')


    # Switch using production controls, with the real account-scoped status endpoint.
    for width in (1440,390):
        page.set_viewport_size(dict(width=width,height=900))
        assert page.get_by_role('group',name='邮箱文件夹').get_by_role('button').all_text_contents()==['待回复','已回复','历史邮件']
        for folder in ('mail','archive'):
            page.locator(f'.rail [data-tab="{folder}"]').click()
            until(f"tab==='{folder}' && !paging")
        page.locator('.rail [data-tab="calls"]').click()
        until("tab==='calls' && document.getElementById('phone-state').textContent==='Zoom Phone 尚未配置。'")
        assert page.locator('#phone-view').is_visible() and not page.locator('#board').is_visible()
        assert not page.locator('#new-mail').is_visible() and not page.locator('#send').is_visible()
        assert not page.locator('#phone-retry').is_visible()
        page.screenshot(path=out/f'calls-{width}.png')
        after=len(traffic)
        page.evaluate('refreshBackground()')
        assert len(traffic)==after
        page.locator('#mail-entry').click()
        assert page.locator('#mail-folders').is_hidden() and page.locator('#phone-view').is_visible()
        page.locator('#mail-entry').click()
        page.locator('.rail [data-tab="archive"]').click()
        until("tab==='archive' && !paging")
        assert not page.locator('#phone-view').is_visible() and page.locator('#board').is_visible()
        page.locator('.rail [data-tab="drafts"]').click()
        until("tab==='drafts' && !paging")
    assert not errors,errors
    assert all(method=='GET' and box is None for method,path,box in traffic if path=='/review/phone-sync')
    print('PASS Desktop/mobile mailbox folders, protected read-only calls, status without a mailbox grant, folder return')
