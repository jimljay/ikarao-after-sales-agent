"""Exercise editing a form customer's profile through the workbench, with local synthetic mail."""
import argparse
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

from browser_fixture import synthetic_page
from test_api import HEADERS
from test_workbench import TestWorkbench
from app import mail_sync


def run(out):
    root = Path.cwd()
    html = (root/'app/static/workbench.html').read_text().replace(
        '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text())
    fixture = '\n'.join((root/'tests'/name).read_text() for name in
                        ('workbench_ui_fixture.js', 'fast_reply_ui_fixture.js'))
    html = html.replace('<script nonce="__NONCE__">',
                        '<script>window.nativeProfileFetch=window.fetch.bind(window);' +
                        fixture.replace('</script>',r'<\/script>') + '</script><script>', 1
                        ).replace('\ninit();','\nbootFastInbox();')
    relay = 'Forms <no-reply@powerfulform.com>'
    customer = 'case03@example.test'
    subject = 'Amazon Product Support!'
    body = 'Name: Sample Customer\nEmail: '+customer+'\nDescription Of Problem: There is no sound.'
    path = '/review/threads/case03/customer-profile'
    errors, outgoing, delayed = [], [], []
    fault = ''
    with ExitStack() as stack:
        fx = TestWorkbench()
        fx.setUp()
        stack.callback(fx.doCleanups)
        stack.callback(fx.tearDown)
        turn = dict(id='message03',subject=subject,sender=relay,body=body,attachments=[])
        data = dict(fx.data,thread_id='case03',latest_customer_message_id=turn['id'],subject=subject,turns=[turn])
        mail_sync.store().save(data,dict(reply_state='pending',customer=customer,latest_customer_message_id='message03'),[])
        page = stack.enter_context(synthetic_page(out,viewport={'width':1440,'height':900}))
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.set_default_timeout(6000)
        def handle(route):
            request=route.request
            if urlsplit(request.url).path=='/workbench':
                return route.fulfill(content_type='text/html',body=html)
            if urlsplit(request.url).path!=path:return route.abort()
            args={}
            if request.method=='PUT':
                outgoing.append(request.post_data_json)
                args['json']=outgoing[-1]
            res=fx.client.request(request.method,path,headers=HEADERS,**args)
            assert res.status_code==200,res.status_code
            value=res.json()
            if request.method=='GET':
                assert value['email']==customer
                if fault=='delay':
                    delayed.append((route,value))
                    return
                if fault=='other turn':value['inquiry']['latest_message_id']='message100'
                if fault=='other customer':value['email']=value['inquiry']['email']='unrelated@example.test'
                if fault=='wrong sender':value['form_sender']='Other <elsewhere@example.test>'
            route.fulfill(json=value)
        page.route('**/*',handle)
        page.goto('https://fixture.test/workbench')
        page.wait_for_function("selected?.thread_id==='case01'&&!selected.fromList")
        page.evaluate("""([sender,subject,body])=>{
          const form=fixture.inbox[2];form.body='Previous saved reply';form.thread.subject=subject;
          Object.assign(form.thread.turns[0],{sender,subject,body});
          const normal=window.fetch;
          window.fetch=(url,opts)=>String(url).endsWith('/case03/customer-profile')?window.nativeProfileFetch(url,opts):normal(url,opts);
        }""",[relay,subject,body])
        loc=page.locator
        edit=loc('#customer-edit')
        edit.wait_for(state='visible')
        loc('[data-id="case03"]').click()
        page.wait_for_function("selected?.thread_id==='case03'&&!selected.fromList&&document.querySelector('#customer-profile-panel').getAttribute('aria-busy')==='false'&&(document.querySelector('#profile-email').textContent||document.querySelector('#customer-error').textContent)")
        assert edit.is_visible(),loc('#customer-error').inner_text()
        loc('#editor').fill('Keep this unsaved reply.')
        edit.click()
        loc('#customer-phone').fill('202-555-0103')
        loc('#customer-profile-save').click()
        page.wait_for_function("document.querySelector('.device-purchase').innerText.includes('202-555-0103')")
        assert outgoing[-1]['email']==customer and outgoing[-1]['fields']=={'phone':'202-555-0103'}
        assert loc('#editor').input_value()=='Keep this unsaved reply.'
        for fault in ['other turn','other customer','wrong sender']:
            page.evaluate("void document.querySelector('#customer-retry').onclick()")
            page.wait_for_function("document.querySelector('#customer-error').textContent.includes('当前来信已变化')")
            assert not edit.is_visible() and loc('#editor').input_value()=='Keep this unsaved reply.'
        fault='delay'
        page.evaluate("void document.querySelector('#customer-retry').onclick()")
        for _ in range(60):
            if delayed:break
            page.wait_for_timeout(40)
        assert delayed
        loc('[data-id="case01"]').click()
        page.wait_for_function("selected?.thread_id==='case01'&&!selected.fromList&&document.querySelector('#profile-email').textContent==='case01@example.test'")
        loc('#editor').fill('A different unsaved reply.')
        ordinary_reply=loc('#editor').input_value()
        assert 'A different unsaved reply.' in ordinary_reply
        for route,value in delayed:route.fulfill(json=value)
        page.wait_for_timeout(120)
        assert edit.is_visible() and customer!=loc('#profile-email').text_content()
        assert loc('#editor').input_value()==ordinary_reply
        assert not errors,errors
        fx.gmail.update_review_draft.assert_not_called()
        fx.gmail.send_review_snapshot.assert_not_called()
        print('PASS ordinary and verified form edit, real save to form customer, retained unsaved reply, mismatched customer/message/sender blocked and late profile discarded')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path,required=True)
    target=parser.parse_args().output
    target.mkdir(parents=True,exist_ok=True)
    run(target)
