"""Offline Chrome integration test: two inboxes deliberately use the same thread and draft IDs."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from browser_fixture import synthetic_page, open_reply_options

parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True)
out = Path(parser.parse_args().output).resolve()
out.mkdir(parents=True, exist_ok=True)
root = Path(__file__).resolve().parents[1] / 'app/static'
nonce = 'c3ludGhldGlj'
html = (root/'workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'workbench_features.js').read_text()).replace('__NONCE__', nonce)
csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
       "connect-src 'self'; img-src 'self' data: blob:; base-uri 'none'; form-action 'self'")
url = 'https://fixture.test/workbench'
errors, checks, requests, changes, starts = [], [], [], [], []
admin, configured, personal = True, True, None


def box(key, revision):
    return dict(id=key, email=key+'@example.test', enabled=True, available=True, status='connected',
                sender_name='', channel='官网邮箱' if key == 'default' else 'Gmail',
                revision=revision, default_signature='Regards,\n'+key, auto_draft=False,
                reply_language='auto', member_ids=None if key == 'default' else ['demo'])


boxes = {k:box(k, i) for i,k in enumerate(['default', 'returns'])}
boxes['old'] = dict(box('old', 5), available=False, status='reauth_required')
user = dict(id='demo', role='staff', active=True, name='示例客服')


saved_replies={}

def intercept(route):
    global personal
    req = route.request
    u = urlsplit(req.url)
    path = u.path
    if u.netloc != 'fixture.test' or path.endswith('/send'):
        errors.append('unexpected outbound operation '+path)
        return route.abort()
    if path == '/workbench':
        return route.fulfill(content_type='text/html', headers={'Content-Security-Policy': csp}, body=html)
    key = req.headers.get('x-mailbox-id')
    obj = boxes.get(key)
    post = req.post_data_json if req.headers.get('content-type') == 'application/json' else {}
    requests.append((path,key))
    if path == '/review/mailboxes':
        items = [b for b in boxes.values() if admin or b['available'] and 'demo' in (b['member_ids'] or [])]
        return route.fulfill(json=dict(mailboxes=items, admin=admin, oauth_configured=configured,
                                       selected_id=next((b['id'] for b in items if b['available']), None)))
    if path == '/review/users':
        assert admin
        return route.fulfill(json={'users':[user,dict(user,id='other',name='另一位客服'),dict(user,id='hidden',active=False)]})
    if path == '/review/mailboxes/oauth/start':
        assert admin and configured
        starts.append(post)
        return route.fulfill(json=dict(authorization_url='https://accounts.google.com/o/oauth2/v2/auth?test=1',expires_in=300))
    if path.startswith('/review/mailboxes/') and req.method == 'PUT':
        obj = boxes[path.split('/')[-1]]
        assert admin and post['revision'] == obj['revision']
        changes.append(post)
        obj.update(post)
        obj['revision'] += 1
        if 'enabled' in post:
            obj.update(available=obj['enabled'],status='connected' if obj['enabled'] else 'disabled')
        return route.fulfill(json={'mailbox':obj})
    if not (path in ['/review/status','/review/profile'] and not key):
        if not obj or req.headers.get('x-mailbox-revision') != str(obj['revision']) or not obj['available']:
            return route.fulfill(status=409,headers={'X-Mailbox-State':'unavailable'},json={'detail':'邮箱已变更'})
    if path in ['/review/status','/review/profile']:
        result = dict(mailbox=obj['email'] if obj else None,user=dict(user,id='admin',role='admin',name='示例管理员') if admin else user,send_enabled=bool(obj))
    elif path == '/review/settings':
        if req.method == 'PUT':
            personal = post['signature']
        result = dict(personal=dict(signature=obj['default_signature'] if personal is None else personal,
                                    signature_configured=personal is not None,revision=2 if personal is not None else 1),
                      company=dict(tracking_default=True))
    elif path == '/review/channels':
        result = dict(ai_available=True,channels=[dict(id='official',mailbox=obj['email'],available=True,can_send=True,can_compose=True)])
    elif path == '/review/automation':
        result = dict(enabled=False,ready=True)
    elif path == '/review/mailbox':
        result = dict(threads=[dict(id='same', thread_id='same',latest_customer_message_id='m',subject='产品使用咨询 · '+key,
                                    customer='customer@example.test',reply_state='pending',has_agent_draft=True)],total=1,next_page_token='')
    elif path == '/review/threads/same':
        turn=dict(id='m',sender='customer@example.test',body='Can I use two microphones together?')
        result=dict(mailbox_id=key,thread_id='same',selected_message_id='m',selected_message=turn,turns=[turn],
                    latest_customer_message_id='m',reply_state='pending')
    elif path.endswith('/prepare-reply'):
        result = dict(status='ready',draft=dict(id='draft',thread_id='same',revision='r1',thread_revision='v1',latest_customer_message_id='m',
                      to='customer@example.test',subject='产品使用咨询 · '+key,body=saved_replies.get(key,'Reply from '+key),
                      turns=[dict(id='m',sender='customer@example.test',body='Can I use two microphones together?')]))
    elif path.endswith('/customer-profile'):
        result = dict(email='customer@example.test',profile=dict(fields={},revision=1,purchases=[]),inquiry=dict(models=['Break X1']))
    elif path.endswith('/composer'):
        result = dict(uploads=[],tracking=False)
    elif path.endswith('/staged-uploads'):
        result = dict(items=[])
    elif path.endswith('/presence'):
        result = dict(busy=False)
    elif path.startswith('/review/working-text/'):
        result=dict(edit_id=post.get('edit_id')) if req.method=='PUT' else dict(removed=True)
    elif path=='/review/drafts/out' and req.method=='PUT':
        result=dict(post,id='out',thread_id='new',new_mail=True,revision='v2')
    elif path=='/review/drafts/draft' and req.method=='PUT':
        saved_replies[key]=post['body']
        result=dict(post,id='draft',thread_id='same',latest_customer_message_id='m',revision='r2')
    elif path == '/review/compose/drafts':
        assert post['channel']=='official'
        result = dict(draft=dict(post,id='out',new_mail=True,revision='v1',thread_id='new'))
    elif path == '/review/drafts/out/uploads':
        result = dict(id='file',filename='sample.txt',size=3)
    elif path == '/review/drafts/out/prepare-send':
        assert post['upload_ids']==['file']
        result = dict(token='sample',mailbox=obj['email'],draft=dict(post,id='out',thread_id='new',
                      reply_body=post['body'],attachments=[dict(filename='sample.txt')]))
    elif path == '/review/send-previews/sample' and req.method=='DELETE':
        result = {}
    else:
        errors.append('unexpected route '+path)
        return route.abort()
    return route.fulfill(json=result)


with synthetic_page(out,viewport={'width':1440,'height':900},locale='zh-CN') as page:
    page.set_default_timeout(3500)
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.on('dialog',lambda d:d.accept())
    page.route('**/*',intercept)
    page.add_init_script("""window.open=()=>window.mockPopup={closed:false,
      location:{replace(url){window.mockURL=url}},close(){this.closed=true}}""")
    def until(expr):
        for _ in range(140):
            if page.evaluate(expr):
                return
            page.wait_for_timeout(25)
        raise AssertionError((expr,errors,requests[-5:],page.locator('#write-note').text_content()))
    def passed(label):
        checks.append(label)
        print('PASS',label,flush=True)
    click=page.click
    shot=lambda name:page.screenshot(path=out/(name+'.png'))
    page.goto(url)
    until("document.querySelector('#editor').value==='Reply from default'")
    assert page.locator('#inbox-selector option').count()==2
    page.fill('#editor','Local unsaved reply')
    page.select_option('#inbox-selector','returns')
    page.wait_for_url('**?inbox=returns')
    until("document.querySelector('#editor').value==='Reply from returns'")
    page.select_option('#inbox-selector','default')
    page.wait_for_url('**?inbox=default')
    until("document.querySelector('#editor').value==='Local unsaved reply'")
    passed('Edited reply survives switching inbox and excludes revoked mailbox')
    click('#open-settings')
    click('#to-mailboxes')
    page.wait_for_selector('.mb-entry')
    shot('manage')
    page.locator('.mb-entry').nth(1).click()
    assert page.locator('#mb-members input').count()==2 and not page.is_checked('#mb-auto')
    page.fill('#mb-name','Ikarao Support')
    page.fill('#mb-signature','Thank you,\nTeam B  ')
    page.select_option('#mb-language','fr')
    page.check('#mb-members input[value=other]')
    page.fill('#mb-channel','海外客服')
    page.check('#mb-auto')
    shot('edit')
    page.set_viewport_size({'width':390,'height':844})
    shot('mobile')
    assert page.evaluate("document.querySelector('#mb-scroll').scrollWidth<=document.querySelector('#mb-scroll').clientWidth")
    click('#mb-save')
    page.wait_for_selector('.mb-entry')
    assert changes[-1]==dict(revision=1,member_ids=['demo','other'],reply_language='fr',auto_draft=True,
                             channel='海外客服',sender_name='Ikarao Support',default_signature='Thank you,\nTeam B  ')
    page.set_viewport_size({'width':1440,'height':900})
    for state in [False,True]:
        page.locator('.mb-entry').nth(1).click()
        click('#mb-toggle')
        page.wait_for_selector('.mb-entry')
        assert changes[-1]['enabled']==state
    passed('Admin edits all fields, member assignment, disable/enable, responsive dialog')
    page.locator('.mb-entry').nth(2).click()
    click('#mb-authorize')
    until('!!window.mockURL')
    assert starts[-1]==dict(mailbox_id='old',revision=5)
    page.evaluate('mockPopup.close();window.dispatchEvent(new Event("focus"))')
    until("document.querySelector('#mb-auth').classList.contains('hidden')")
    click('#mb-close')
    assert page.input_value('#editor')=='Local unsaved reply'
    click('#new-mail')
    click('#write-cc-toggle')
    for field,value in dict(cc='copy@example.test',subject='Case',body='Do not overwrite').items():
        page.fill('#write-'+field,value)
    page.wait_for_selector('#write-preview:enabled')
    assert page.is_visible('#write-preview')
    page.evaluate("""const realFetch=window.fetch;
      window.fetch=async (url,opts)=>{
        const result=await realFetch(url,opts);
        if(url==='/review/settings'&&opts.headers['X-Mailbox-Id']==='returns'&&!window.releasePrefs)
          await new Promise(resolve=>window.releasePrefs=resolve);
        return result;
      }""")
    page.select_option('#write-channel','returns')
    until('!!window.releasePrefs')
    assert page.is_disabled('#write-save')
    page.select_option('#write-channel','default')
    until("!document.querySelector('#write-save').disabled")
    page.evaluate("window.releasePrefs()")
    page.wait_for_timeout(60)
    assert page.input_value('#write-channel')=='default' and page.text_content('#write-signature').endswith('default')
    passed('Late sender settings cannot overwrite a newer choice')
    page.select_option('#write-channel','returns')
    until("document.querySelector('#write-signature').textContent==='Thank you,\\nTeam B  '")
    assert page.input_value('#write-language')=='fr'
    page.evaluate('window.mockURL=null')
    page.select_option('#write-channel','__add__')
    until('!!window.mockURL')
    assert starts[-1]=={}
    page.evaluate("""window.dispatchEvent(new MessageEvent('message',{origin:location.origin,source:window,
        data:{type:'ikarao-mailbox-oauth',ok:true}}))""")
    boxes['extra']=dict(box('extra',1),member_ids=[])
    boxes['default'].update(revision=1,member_ids=[])
    page.evaluate("""const evt=new MessageEvent('message',{origin:location.origin,
      data:{type:'ikarao-mailbox-oauth',ok:true}});
      Object.defineProperty(evt,'source',{value:mockPopup});window.dispatchEvent(evt)""")
    until("document.querySelector('#write-channel').value==='extra'&&!document.querySelector('#write-save').disabled")
    assert [page.input_value('#write-'+f) for f in ['to','cc','subject','body']]==['','copy@example.test','Case','Do not overwrite']
    assert page.input_value('#editor')=='Local unsaved reply'
    shot('compose')
    passed('Reauthorization targets exact revision, popup return retains reply and all new mail fields')
    click('#write-signature-edit')
    page.fill('#settings-signature','')
    click('#settings-save')
    until("!document.querySelector('#settings-dialog').open")
    assert page.text_content('#write-signature')==page.text_content('#reply-signature')==''
    passed('Explicit personal blank overrides both mailbox signatures')
    page.fill('#write-to','test@example.test')
    until("document.querySelector('#write-note').textContent==='草稿已同步'")
    assert page.is_disabled('#write-channel')
    page.set_input_files('#write-file',dict(name='sample.txt',mimeType='text/plain',buffer=b'abc'))
    page.wait_for_selector('[data-write-remove=file]')
    click('#write-preview')
    page.wait_for_selector('#write-review')
    assert 'extra@example.test' in page.text_content('#write-summary') and page.is_disabled('#write-send')
    click('#write-back')
    click('#write-close')
    assert all(k=='extra' for path,k in requests if '/out/' in path or '/compose/' in path or 'send-previews' in path)
    assert all(k in ('default','returns') for path,k in requests if '/draft/' in path or '/same/' in path)
    passed('Draft binding, XHR upload, preview and cancellation isolated from original inbox, no sending')
    page.goto(url)
    until("document.querySelector('#editor').value==='Local unsaved reply'")
    page.select_option('#inbox-selector','returns')
    page.wait_for_url('**?inbox=returns')
    until("document.querySelector('#editor').value==='Reply from returns'")
    assert 'returns' in page.text_content('#thread-subject')
    assert page.input_value('#reply-language')=='auto'
    open_reply_options(page)
    page.select_option('#reply-language','fr')
    page.evaluate('selectDraftLanguage(selected)')
    assert page.input_value('#reply-language')=='fr'
    open_reply_options(page)
    page.select_option('#reply-language','auto')
    page.evaluate('selectDraftLanguage(selected)')
    assert page.input_value('#reply-language')=='auto'
    page.set_viewport_size({'width':390,'height':844})
    assert page.is_visible('#inbox-selector')
    assert page.evaluate("document.querySelector('.top').scrollWidth<=document.querySelector('.top').clientWidth")
    shot('mobile-inbox')
    page.set_viewport_size({'width':1440,'height':900})
    passed('Switching inbox clears matching thread and draft IDs')
    admin=False
    page.goto(url+'?inbox=returns')
    until("document.querySelector('#editor').value==='Reply from returns'")
    assert page.locator('#inbox-selector option').count()==1
    click('#open-settings')
    assert page.is_hidden('#to-mailboxes')
    click('#settings-close')
    click('#new-mail')
    assert page.locator('#write-channel option').count()==1
    click('#write-close')
    boxes['returns'].update(available=False,status='reauth_required')
    click('#new-mail')
    until("document.querySelector('#new-mail').disabled")
    assert page.is_disabled('#write-save') and page.is_disabled('#write-preview')
    assert 'returns' in page.locator('#write-channel option').first.text_content()
    click('#write-close')
    assert page.is_disabled('#send') and page.input_value('#editor')=='Reply from returns'
    boxes['returns'].update(available=True,status='connected')
    passed('Lost access blocks new drafts and replies with no fallback')
    start=len(requests)
    page.goto(url+'?inbox=default')
    until("document.querySelector('#new-mail').disabled")
    assert not any(path=='/review/mailbox' for path,k in requests[start:])
    passed('Assigned staff only, unavailable requested ID never opens another inbox')
    admin=True
    configured=False
    page.goto(url+'?inbox=old')
    until("document.querySelector('#new-mail').disabled")
    click('#open-settings')
    click('#to-mailboxes')
    page.wait_for_selector('.mb-entry')
    assert page.is_disabled('#mb-add')
    passed('Admin can manage without active inbox, missing OAuth setup disables add')
    assert not errors,errors
    (out/'results.json').write_text(json.dumps(dict(checks=checks,errors=errors),ensure_ascii=False,indent=2))
