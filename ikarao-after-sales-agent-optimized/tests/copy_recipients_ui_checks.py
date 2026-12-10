"""Chrome, real authenticated draft routes, isolated storage and an in-memory MIME transport."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlsplit

from browser_fixture import synthetic_page, open_reply_options
from test_workbench_dec08 import H, NewMail

parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True)
out = Path(parser.parse_args().output)
out.mkdir(exist_ok=True, parents=True)
root = Path(__file__).resolve().parents[1]
if (root/'.env').exists():
    raise RuntimeError('Use a checkout without credentials')

with ExitStack() as stack:
    fixture = NewMail()
    fixture.setUp()
    stack.callback(fixture.doCleanups)
    stack.callback(fixture.tearDown)
    pool = stack.enter_context(ThreadPoolExecutor(1))
    def server(method,path,**kw):
        return pool.submit(fixture.client.request,method,path,headers=H,**kw).result(timeout=8)

    service=fixture.gmail.service.users()
    drafts=fixture.transport
    def encode(data):
        return base64.urlsafe_b64encode(data).decode()
    customer='reader@example.test'
    def original(tid):
        return dict(id='m-'+tid,internalDate='1800000000000',labelIds=['INBOX'],
                    payload=dict(mimeType='text/plain',body=dict(data=encode(b'Please check the microphone.')),
                    headers=[dict(name=k,value=v) for k,v in [('From',customer),('Subject','Microphone setup'),('Message-ID','<'+tid+'@example.test>')]]))
    service.threads().get.side_effect=lambda id,**kw:MagicMock(execute=lambda:dict(id=id,messages=[] if id=='new' else [original(id)]))
    raw={}
    for tid in ('first','second'):
        msg=EmailMessage()
        msg['From']=fixture.settings.support_email
        msg['To']=customer
        msg['Subject']='Re: Microphone setup'
        msg['In-Reply-To']='<'+tid+'@example.test>'
        if tid=='first':
            msg['Cc']='"Support, Desk" <desk@example.test>'
            msg['Bcc']='archive@example.test'
        msg.set_content('Editable response for '+tid+'.')
        raw[tid]=dict(id=tid,message=dict(id='draft-'+tid,threadId=tid,raw=encode(msg.as_bytes())))
    def store(body,id='new',**kw):
        raw[id]=dict(id=id,message=dict(body['message'],id='draft-'+id,threadId=id))
        return MagicMock(execute=lambda:raw[id])
    drafts.get.side_effect=lambda id,**kw:MagicMock(execute=lambda:raw[id])
    drafts.create.side_effect=store
    drafts.update.side_effect=store
    drafts.send.side_effect=AssertionError('Delivery is outside this test')
    # Use production page assets and normal list selection. Only startup/discovery is
    # stubbed. GET draft, composer, create, save, preview and cancel use real routes.
    html=server('GET','/workbench').text
    setup="""status={mailbox:MAILBOX,user:{id:'fixture',role:'admin'},send_enabled:true};
      $('mailbox').textContent=MAILBOX;$('auto-status').textContent='合成邮箱';
      mailToolsStart().then(()=>changeTab('drafts'));""".replace('MAILBOX',repr(fixture.settings.support_email))
    assert '\ninit();' in html
    html=html.replace('\ninit();','\n'+setup)
    page=stack.enter_context(synthetic_page(out,viewport=dict(width=1360,height=824),locale='zh-CN'))
    page.set_default_timeout(5500)
    errors=[];writes=[];held=[];delay=True
    page.on('pageerror',lambda e:errors.append(str(e)))
    def handle(route):
        req=route.request;url=urlsplit(req.url);path=url.path
        assert url.netloc=='fixture.test' and not path.endswith('/send')
        if path=='/workbench':
            return route.fulfill(body=html,content_type='text/html')
        if path=='/review/mailbox':
            items=[dict(id=t,thread_id=t,subject='Microphone setup',reply_state='pending',customer=customer,
                        latest_customer_message_id='m-'+t,has_agent_draft=True,cc='inbound-only@example.test') for t in ('first','second')]
            return route.fulfill(json=dict(threads=items,total=2,next_page_token=''))
        if path.endswith('/prepare-reply'):
            tid=path.split('/')[3]
            result=server('GET','/review/drafts/'+tid)
            assert result.status_code==200,result.text
            ready=dict(status='ready',draft=result.json())
            if delay and tid=='first':
                held.append((route,ready))
                return
            return route.fulfill(json=ready)
        if path in ['/review/threads/first','/review/threads/second']:
            tid=path.split('/')[-1];turn=dict(id='m-'+tid,sender=customer,body='Please check the microphone.')
            return route.fulfill(json=dict(thread_id=tid,latest_customer_message_id=turn['id'],selected_message_id=turn['id'],
                                          selected_message=turn,reply_state='pending',turns=[turn]))
        if path.endswith('/customer-profile'):
            return route.fulfill(json=dict(email=customer,profile=dict(fields={},revision=1,purchases=[]),inquiry=dict(models=[])))
        if path.endswith('/presence'):
            return route.fulfill(json=dict(busy=False))
        if path=='/review/channels':
            return route.fulfill(json=dict(channels=[dict(id='official',available=True,can_send=True,can_compose=True,mailbox=fixture.settings.support_email)]))
        kw={'json':req.post_data_json} if req.post_data else {}
        result=server(req.method,path+('?'+url.query if url.query else ''),**kw)
        if req.method in ('POST','PUT'):writes.append((path,req.post_data_json,result.status_code))
        return route.fulfill(status=result.status_code,json=result.json())
    page.route('**/*',handle)
    page.goto('https://fixture.test/workbench')
    loc,wait=page.locator,page.wait_for_function
    def click(id):
        loc('#'+id).click()
    wait("selected?.thread_id==='first'&&selected.fromList")
    click('reply-copies')
    assert loc('#cc').input_value()=='' and loc('#bcc').input_value()==''
    loc('#cc').fill('edited.during.load@example.test')
    delay=False
    assert len(held)==1
    response,ready=held.pop()
    response.fulfill(json=ready)
    wait("selected?.id==='first'&&!$('send').disabled")
    assert loc('#cc').input_value()=='edited.during.load@example.test'
    assert loc('#bcc').input_value()=='archive@example.test'
    page.locator('[data-id=second]').click()
    wait("selected?.id==='second'&&!$('send').disabled")
    page.locator('[data-id=first]').click()
    print('PASS Inbound copies do not become reply recipients; a delayed stored draft preserves the edited address and loads its other field')
    wait("selected?.id==='first'&&!$('send').disabled")
    assert page.inner_text('#reply-copies')=='抄送 1 · 密送 1'
    assert loc('#recipient').inner_text()==customer and loc('#reply-from').is_visible()
    editor=loc('#editor')
    assert editor.bounding_box()['height']>400 and loc('#recipient').is_visible()
    print('Editable body at 1360 x 824:',round(editor.bounding_box()['height']),'CSS px including padding; separate managed signature visible.')
    page.screenshot(path=out/'01-reply.png')
    page.set_viewport_size(dict(width=390,height=844))
    for key in ('recipient','reply-copies','send','options-toggle'):
        box=loc('#'+key).bounding_box()
        assert box and 0<=box['x'] and box['x']+box['width']<=391,(key,box)
    open_reply_options(page)
    assert loc('#track-mail').is_visible()
    page.keyboard.press('Escape')
    page.set_viewport_size(dict(width=1360,height=824))
    open_reply_options(page)
    assert loc('#reply-language').input_value()=='auto' and loc('#track-mail').is_visible()
    page.keyboard.press('Escape')
    click('reply-copies')
    assert page.input_value('#cc')=='"Support, Desk" <desk@example.test>'
    loc('#cc').fill('agent@example.test, second@example.test')
    loc('#bcc').fill('')
    click('reply-copies')
    assert page.inner_text('#reply-copies')=='抄送 2 · 密送'
    click('send')
    loc('#confirmation').wait_for()
    assert loc('#confirm-cc').inner_text()=='agent@example.test, second@example.test' and loc('#confirm-bcc').inner_text()=='无'
    click('cancel')
    assert 'archive@example.test'==server('GET','/review/drafts/first').json()['bcc']
    click('save')
    wait("!dirty()&&!savePromise")
    fresh=server('GET','/review/drafts/first').json()
    assert fresh['cc']=='agent@example.test, second@example.test' and fresh['bcc']==''
    page.locator('[data-id=second]').click()
    wait("selected?.id==='second'&&!$('send').disabled")
    assert page.inner_text('#reply-copies')=='抄送 · 密送'
    page.locator('[data-id=first]').click()
    wait("selected?.id==='first'&&!$('send').disabled")
    assert page.inner_text('#reply-copies')=='抄送 2 · 密送'
    print('PASS existing MIME addresses, quoted comma, independent preview, clearing Bcc, explicit save, switch and reopen')
    click('reply-copies');loc('#bcc').fill('agent@example.test')
    click('send')
    wait("document.getElementById('toast').textContent.includes('重复')")
    assert not loc('#confirmation').is_visible() and loc('#bcc').input_value()=='agent@example.test'
    loc('#bcc').fill('audit@example.test');click('reply-copies')
    loc('#editor').fill('Human reply retained while composing.')
    click('new-mail')
    loc('#write-to').fill('new@example.test');loc('#write-subject').fill('New message');loc('#write-body').fill('New mail with separate recipients.')
    for name,value in [('cc','desk@example.test'),('bcc','record@example.test')]:
        click('write-'+name+'-toggle');loc('#write-'+name).fill(value);click('write-'+name+'-toggle')
    click('write-save');wait("$('write-note').textContent.includes('已保存')")
    assert server('GET','/review/drafts/new').json()['bcc']=='record@example.test'
    click('write-bcc-toggle');loc('#write-bcc').fill('changed@example.test');click('write-preview')
    loc('#write-review').wait_for()
    assert all(v in loc('#write-summary').inner_text() for v in ['new@example.test','desk@example.test','changed@example.test'])
    assert not loc('#write-send').is_enabled()
    page.screenshot(path=out/'02-compose-review.png')
    click('write-back');assert loc('#write-bcc').input_value()=='changed@example.test'
    click('write-close')
    assert loc('#editor').input_value()=='Human reply retained while composing.'
    click('send');loc('#confirmation').wait_for()
    assert loc('#confirm-bcc').inner_text()=='audit@example.test' and not loc('#final-send').is_enabled()
    click('cancel');click('new-mail');assert loc('#write-bcc').input_value()=='changed@example.test'
    assert not errors,errors
    drafts.send.assert_not_called()
    print('PASS duplicate rejection retains edit, real standalone MIME create/save/preview, cancellation and separate reply/new envelope')
