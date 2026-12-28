# -*- coding: utf-8 -*-
"""Offline Chrome acceptance of the exact workbench source using synthetic data.
Run with Playwright Chromium or macOS Chrome: --output /private/preview/path.
No real Gmail, ERP, model, credentials, customer data or sends are accessed.
"""
import argparse
import json
import re
from pathlib import Path
from browser_fixture import synthetic_page, open_reply_options
from learning_center_ui import exercise_learning
ROOT=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser();parser.add_argument('--output',required=True);args=parser.parse_args()
out=Path(args.output).resolve();out.mkdir(parents=True,exist_ok=True)
html=(ROOT/'app/static/workbench.html').read_text()
features=(ROOT/'app/static/workbench_features.js').read_text()
fixture=(ROOT/'tests/workbench_ui_fixture.js').read_text().replace('</script>','<\\/script>')
html=html.replace('/*__FEATURES__*/',features).replace('\ninit();','\nfixtureBoot();')
html=html.replace('<script nonce="__NONCE__">','<script>'+fixture+'</script><script>',1)
ids=re.findall(r'\bid="([^"<>]+)"',html.split('<script>')[0]);assert len(ids)==len(set(ids))
preview=out/'workbench-synthetic-preview.html';preview.write_text(html)
checks=[]
def passed(name):checks.append(name);print('PASS '+name,flush=True)
with synthetic_page(out, viewport={'width':1440,'height':980}, device_scale_factor=1) as page:
    errors=[];uploads=[];page.on('pageerror',lambda e:errors.append(str(e)))
    def route_fixture(route):
        if route.request.resource_type=='document':route.fulfill(status=200,content_type='text/html',body=html)
        elif '/review/product-knowledge/upload?' in route.request.url:
            uploads.append(route.request.url);route.fulfill(status=200,content_type='application/json',body=json.dumps({'id':'demo-source'}))
        else:route.abort()
    page.route('**/*',route_fixture)
    def shot(name):
        page.evaluate("document.getElementById('toast').classList.add('hidden')")
        page.screenshot(path=str(out/name))
    def loaded(email):page.wait_for_function("email=>document.getElementById('profile-email').textContent===email",arg=email)
    def details():
        if not page.locator('#details-panel').is_visible():page.locator('#show-details').click()
        page.locator('#details-panel').wait_for(state='visible')
    def close_details():
        if page.locator('#details-panel').is_visible():page.locator('#close-details').click()
    page.goto('http://fixture.test/workbench');loaded('alex@example.test')
    scores=page.locator('#details-panel #draft-triage')
    assert scores.count()==1 and not scores.is_visible()
    details()
    assert scores.inner_text()=='本轮情绪 E2 · 优先级 4/5'
    assert '本轮情绪' not in page.locator('#editor').input_value()
    page.evaluate("showQuality({...selected,stale:true})")
    assert scores.count()==0
    page.evaluate("showQuality({...selected,support_plan:{current_emotion:'E4',priority:6}})")
    assert scores.count()==0
    page.evaluate("showQuality({...selected,support_plan:{peak_emotion:'E3',priority:true}})")
    assert scores.count()==0
    page.evaluate("showQuality({...selected,latest_customer_message_id:'demo-old'})")
    assert scores.count()==0
    page.evaluate("showQuality({...selected,support_plan:{current_emotion:'E1',priority:'5'}})")
    assert scores.inner_text()=='本轮情绪 E1'
    page.evaluate("showQuality({...selected,support_plan:{priority:1}})")
    assert scores.inner_text()=='优先级 1/5'
    page.evaluate("showQuality(selected)")
    close_details()
    passed('Current scores appear only in details, excluding stale, invalid and peak-only values')
    panel=page.locator('#customer-profile-panel');view=page.locator('#customer-profile-view');erp=page.locator('#customer-erp')
    assert panel.locator('.consultation-chip').all_text_contents()==['Break X2','Shell S3']
    def check_boxes(values):
        assert panel.locator('#customer-heading').inner_text()=='咨询设备'
        assert view.locator('dt').all_text_contents()==['SN','渠道','订单号','电话','激活时间']
        boxes=panel.locator('.device-value:visible')
        assert boxes.all_text_contents()==values,boxes.all_text_contents()
        styles=boxes.evaluate_all("""items=>items.map(e=>{
          const s=getComputedStyle(e);
          return [s.boxShadow,s.borderRadius,s.fontSize,s.fontWeight,s.padding,s.lineHeight,s.backgroundColor];
        })""")
        assert len(styles)==6 and all(row==styles[0] for row in styles)
        assert styles[0][0]!='none' and styles[0][1]=='6px' and styles[0][2]=='12px'
        assert boxes.evaluate_all("items=>items.every(e=>e.scrollWidth<=e.clientWidth+1&&e.getBoundingClientRect().right<=innerWidth)")
    def check_two_rows():
        model,sn,channel,order,phone,activation=[box.bounding_box() for box in panel.locator('.device-value:visible').all()]
        edit=page.locator('#customer-edit').bounding_box()
        assert all(abs(box['y']-model['y'])<=2 for box in [sn,channel,edit]),(model,sn,channel,edit)
        assert model['x']<sn['x']<channel['x']<edit['x']
        assert edit['x']+edit['width']>=panel.bounding_box()['x']+panel.bounding_box()['width']-26
        assert order['y']>model['y'] and abs(phone['y']-order['y'])<=2 and order['x']<phone['x']<activation['x'] and abs(activation['y']-order['y'])<=2
        assert all(a['x']+a['width']<=b['x'] for a,b in [(model,sn),(sn,channel),(channel,edit),(order,phone)])
    check_boxes(['Break X2、Shell S3','—','—','—','—','—'])
    check_two_rows()
    for bad in ['地址','@','已关联订单','资料更新时间','条购买']:
        assert bad not in panel.inner_text(),bad
    assert panel.bounding_box()['height']<=84
    assert page.locator('.email-body').first.bounding_box()['y']<400
    assert page.locator('#send').bounding_box()['y']<980
    assert not page.locator('.rail #manage-users,.mobile-tabs #mobile-users').count()
    shot('desktop-inline.png')
    passed('Comparison models share a single box with five empty boxes; mail and send stay visible')
    page.evaluate("fixture.profiles.alpha.inquiry.models=[];document.getElementById('customer-retry').onclick()")
    loaded('alex@example.test')
    check_boxes(['—']*6)
    check_two_rows()
    assert panel.bounding_box()['height']<=84
    shot('empty-inquiry.png')
    page.locator('#customer-edit').click()
    assert page.locator('#customer-edit-form input:not([type=checkbox])').evaluate_all('els=>els.map(e=>e.value)')==['']*5
    page.locator('#customer-product').fill('Break X2、Shell S3')
    page.locator('#customer-profile-save').click()
    page.wait_for_function("document.querySelectorAll('.consultation-chip').length===2")
    assert page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).at(-1).body.inquiry")=={'models':['Break X2','Shell S3'],'revision':1}
    assert page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).at(-1).body.fields")=={}
    assert '客服更正' not in panel.inner_text() and '客服更正' in page.locator('#customer-candidates').text_content()
    passed('All-empty state retains six boxes, never submits dashes; two-model correction updates inquiry only')

    # A new turn in the same conversation invalidates the previous comparison.
    page.evaluate("""()=>{
      fixture.profiles.alpha.inquiry.models=['Shell S3'];fixture.profiles.alpha.inquiry.manual=false;
      fixture.profiles.alpha.inquiry.source={method:'same_conversation_customer_context',message_id:'demo-old'};
      fixture.turnRead=fixture.hold('/review/threads/alpha/customer-profile');
      const view={...selected,turns:[...selected.turns,{id:'new-turn',sender:'alex@example.test',body:'I mean the smaller one from my earlier question.'}]};
      showThread(view);showThread(view);
    }""")
    page.wait_for_function('fixture.waiters.has(fixture.turnRead)')
    assert scores.count()==0
    assert panel.locator('.consultation-chip').count()==0
    assert not page.locator('#thread-messages details[open]').count()
    reads=page.evaluate("fixture.calls.filter(c=>c.path==='/review/threads/alpha/customer-profile'&&c.method==='GET').length")
    page.evaluate('fixture.release(fixture.turnRead)')
    page.wait_for_function("document.querySelector('.consultation-chip')?.textContent==='Shell S3'")
    assert reads==page.evaluate("fixture.calls.filter(c=>c.path==='/review/threads/alpha/customer-profile'&&c.method==='GET').length")
    assert not page.locator('#thread-messages details[open]').count()
    page.evaluate("fixture.profiles.alpha.inquiry.models=['Break X2','Shell S3'];showQuality(selected);showThread(selected)")
    page.wait_for_function("document.querySelectorAll('.consultation-chip').length===2")
    passed('New customer turn clears prior cached models; resolved model appears while history stays folded')

    # Opening an unprepared message while paused still retrieves its resolved inquiry.
    page.evaluate("""()=>{
      fixture.pausedWithoutDraft='beta';fixture.semanticTurns=[
        {id:'b1',sender:'blair@example.test',body:'I was asking about Break X2.'},
        {id:'b2',sender:'blair@example.test',body:'Does that model have the same input?'}];
      const i=fixture.profiles.beta.inquiry;
      Object.assign(i,{models:['Break X2'],source:{method:'llm_inquiry',message_id:'b1',message_ids:['b1','b2']},resolution_status:'resolved'});
      fixture.callStart=fixture.calls.length;openRow('beta');
    }""")
    loaded('blair@example.test')
    assert scores.count()==0
    assert page.locator('#editor').is_visible() and page.locator('#editor').is_editable()
    assert page.locator('#editor').input_value()=='' and page.locator('#send').is_disabled() and not page.locator('#drafting-indicator').is_visible()
    assert panel.locator('.consultation-chip').all_text_contents()==['Break X2']
    assert not page.locator('#thread-messages details[open]').count()
    assert not page.evaluate(r"fixture.calls.slice(fixture.callStart).some(c=>/\/(jobs|generate|send)(?:[/?]|$)/.test(c.path))")
    for message,models in [('Different topic: my tablet has a microphone problem.',[]),
                           ('Which of the two do you mean when you say it?',[]),
                           ('I meant Shell S3, not Break X2.',['Shell S3'])]:
        page.evaluate("""([message,models])=>{
          const thread=fixture.profiles.beta;const id='turn-'+fixture.semanticTurns.length;
          fixture.semanticTurns.push({id,sender:thread.email,body:message});thread.inquiry.models=models;
          thread.inquiry.revision++;thread.inquiry.latest_message_id=id;thread.profile.product_summary={};
          return openRow('beta');
        }""",[message,models])
        loaded('blair@example.test')
        assert panel.locator('.consultation-chip').all_text_contents()==models
        assert not page.locator('#thread-messages details[open]').count()
    passed('Pausing background drafting still opens an editable first reply and resolved devices without sending; four topic outcomes match returned models')
    page.evaluate("""()=>{
      fixture.pausedWithoutDraft=null;delete fixture.semanticTurns;fixture.profiles.beta.inquiry.latest_message_id='demo-current';
      fixture.profiles.beta.profile.product_summary={serial_number:'DEMO-B-SN',order_number:'BETA-ONLY'};
      fixture.profiles.beta.inquiry.models=[];return openRow('alpha')
    }""");loaded('alex@example.test')

    # A pending concurrent resolver must update even when ERP is already ready.
    page.evaluate("""()=>{
      const alpha=fixture.profiles.alpha;alpha.inquiry.resolution_status='pending';
      alpha.inquiry.models=[];alpha.erp.status='ready';document.getElementById('customer-retry').onclick()
    }""")
    loaded('alex@example.test')
    assert page.locator('#inquiry-pending').is_visible()
    page.evaluate("Object.assign(fixture.profiles.alpha.inquiry,{resolution_status:'resolved',models:['Break X2','Shell S3']})")
    page.wait_for_function("document.querySelectorAll('.consultation-chip').length===2 && document.getElementById('inquiry-pending').classList.contains('hidden')")
    assert not page.locator('#thread-messages details[open]').count()
    passed('In-flight consultation resolves automatically after a bounded poll, independently of ERP or opening history')

    # Hidden legacy data is retained; compact fields alone are editable.
    inquiry_revision=page.evaluate('fixture.profiles.alpha.inquiry.revision')
    page.locator('#customer-edit').click()
    assert page.locator('#customer-edit-form input:not([type=checkbox])').count()==5
    page.locator('#customer-phone').fill('+1 202 555 0188')
    page.locator('#customer-profile-save').click()
    page.wait_for_function("document.getElementById('customer-profile-view').textContent.includes('0188')")
    call=page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).at(-1)")
    assert call['body']['email']=='alex@example.test' and call['body']['revision']==8
    assert call['body']['inquiry_revision']==inquiry_revision and 'inquiry' not in call['body']
    assert call['body']['fields']=={'phone':'+1 202 555 0188'}
    assert call['body']['purchases']==[{'id':'purchase-'+str(i)} for i in range(2)]
    preserved=page.evaluate('fixture.profiles.alpha.profile')
    assert preserved['fields']['name']=='Alex Demo' and preserved['fields']['address'].startswith('18 Example')
    assert preserved['product_clues'][9]['address'].startswith('Example address')
    page.locator('#customer-edit').click();page.locator('#customer-product').fill('Discard this edit')
    writes=page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).length")
    page.locator('#customer-edit-cancel').click()
    assert 'Discard this edit' not in view.inner_text()
    assert writes==page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).length")
    passed('Inline save changes only submitted phone; hidden name/address/notes and every record preserved; cancel never writes')

    assert '客服更正' not in view.inner_text() and '人工修改' in page.locator('#customer-candidates').text_content()
    # Never adopt an ERP field, foreign-thread field, or unconfirmed OCR as customer input.
    page.evaluate("const p=fixture.profiles.alpha.profile;Object.assign(p.product_summary,{serial_number:'UNVERIFIED-SN',order_number:'CROSS-THREAD',channel:'ERP-ONLY'});Object.assign(p.product_summary_sources,{serial_number:{thread_id:'alpha',method:'attachment_ocr',reading_status:'read',reading_reliability:'needs_review'},order_number:{thread_id:'beta',method:'customer_mail'},channel:{thread_id:'alpha',method:'lingxing_readonly'}});document.getElementById('customer-retry').onclick()")
    loaded('alex@example.test')
    assert view.locator('dd').all_text_contents()==['—','—','—','+1 202 555 0188','—']
    warning=page.locator('#customer-conflict-status')
    assert '图片中的 SN 待核对' in warning.text_content() and '待核对' not in panel.inner_text()
    assert not any(v in panel.text_content() for v in ['UNVERIFIED-SN','CROSS-THREAD','ERP-ONLY'])
    passed('Source binding keeps unconfirmed OCR, other conversations and ERP-only fields out of view and editor')

    # Historical and ERP records stay in details; edit one explicit row including same-order devices.
    page.evaluate("fixture.profiles.alpha.profile.purchases.push({...fixture.profiles.alpha.profile.purchases[0],id:'second-device',serial_number:'SECOND-EXPLICIT-SN'});document.getElementById('customer-retry').onclick()")
    page.wait_for_function("document.querySelectorAll('[data-edit-product-record]').length===3")
    assert 'DEMO-ORDER-001' not in panel.inner_text()
    details()
    page.locator('[data-edit-product-record="second-device"]').click()
    assert page.locator('#customer-serial_number').input_value()=='SECOND-EXPLICIT-SN'
    page.locator('#purchase-channel-options input:checked').uncheck()
    page.locator('#purchase-channel-options input[value=Walmart]').check()
    page.locator('#customer-profile-save').click()
    page.wait_for_function("document.querySelector('#customer-edit-form').classList.contains('hidden') && document.querySelectorAll('.consultation-chip').length===2")
    call=page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).at(-1).body")
    assert 'inquiry' not in call and call['fields']=={}
    assert call['purchases']==[{'id':'purchase-0'},{'id':'purchase-1'},{'id':'second-device','channel':'Walmart'}]
    assert 'Walmart' not in panel.inner_text()
    details()
    assert page.locator('.customer-clue').count()==10
    assert '资料线索' in page.locator('#customer-purchase-view').inner_text()
    assert 'DEMO-ORDER-001' in page.locator('#customer-purchase-view').inner_text()
    assert 'DEMO-SKU-X2' in erp.inner_text()
    shot('evidence-in-processing-details.png');close_details()
    passed('Historical records/ERP stay in details; second device edit preserves first and current inquiry')

    # 409 retains local edit; no auto-save or discard prompt.
    page.locator('#customer-edit').click();page.locator('#customer-phone').fill('Retained conflict edit')
    page.evaluate('fixture.failSave=true');page.locator('#customer-profile-save').click()
    page.wait_for_function("document.getElementById('customer-error').textContent.includes('资料已有更新')")
    assert page.locator('#customer-phone').input_value()=='Retained conflict edit'
    page.locator('#customer-retry').click();loaded('alex@example.test')
    assert page.locator('#customer-phone').input_value()=='Retained conflict edit'
    page.locator('#customer-edit-cancel').click()
    page.wait_for_function("document.getElementById('customer-edit-form').classList.contains('hidden')")
    passed('Version conflict retains compact editor input and explicit reload recovers')

    # Exact current identity and request epoch isolate all late reads and writes.
    page.evaluate("openRow('beta')");loaded('blair@example.test')
    page.evaluate("fixture.pendingGet=fixture.hold('/review/threads/alpha/customer-profile');status.user.id='fresh-user';openRow('alpha')")
    page.wait_for_function('fixture.waiters.has(fixture.pendingGet)')
    check_boxes(['—']*6)
    page.evaluate("openRow('beta')");loaded('blair@example.test')
    page.evaluate('fixture.release(fixture.pendingGet)');page.wait_for_timeout(70)
    check_boxes(['—','DEMO-B-SN','—','BETA-ONLY','—','—'])
    assert 'DEMO-ORDER-001' not in view.inner_text() and 'BETA-ONLY' in view.inner_text()
    assert 'DEMO-B-SN' in view.inner_text() and '客户凭证' not in view.inner_text()
    shot('customer-sn-and-order.png')
    page.evaluate("openRow('alpha')");loaded('alex@example.test')
    page.locator('#customer-edit').click();page.locator('#customer-phone').fill('Late save alpha')
    page.evaluate("fixture.pendingPut=fixture.hold('/review/threads/alpha/customer-profile','PUT')")
    page.locator('#customer-profile-save').click();page.wait_for_function('fixture.waiters.has(fixture.pendingPut)')
    page.evaluate("openRow('beta')");loaded('blair@example.test');page.evaluate('fixture.release(fixture.pendingPut)');page.wait_for_timeout(70)
    assert 'Late save alpha' not in view.inner_text()
    passed('Late profile GET/PUT cannot render another customer or restore their product selection')

    assert page.locator('#editor').input_value().endswith('\n\nBest regards,\nIkarao Team')
    page.locator('#editor').fill('Unsaved body goes directly to human send preview.')
    writes=page.evaluate("fixture.calls.filter(c=>c.method==='PUT').length")
    page.locator('#send').click();page.locator('#confirmation').wait_for(state='visible')
    assert 'Unsaved body goes directly' in page.locator('#confirm-body').inner_text()
    assert page.locator('#final-send').is_disabled()
    assert writes==page.evaluate("fixture.calls.filter(c=>c.method==='PUT').length")
    page.locator('#cancel').click()
    assert not page.evaluate("fixture.calls.some(c=>c.path.endsWith('/send'))")
    open_reply_options(page)
    page.locator('#tracking-help').click()
    assert '可靠送达' in page.locator('#tracking-dialog').inner_text()
    page.locator('#tracking-close').click()
    passed('Unsaved reply preview remains independent of Save, consent-gated and cancellable; tracking limitations retained')

    page.evaluate("fixtureSetRole('staff')");page.locator('#open-settings').click();page.locator('#settings-dialog').wait_for(state='visible')
    assert not page.locator('#settings-knowledge').is_visible()
    assert page.locator('#settings-scope option[value="company"]').evaluate('(el)=>el.disabled')
    assert page.locator('.directory-row:visible').count()==3 and not page.locator('#settings-save').is_visible()
    assert page.locator('#to-signature').is_visible() and not page.locator('#settings-signature').is_visible()
    assert page.locator('#to-tracking-summary').inner_text()=='已关闭'
    page.locator('#to-tracking').click();assert not page.locator('#settings-scope-row').is_visible()
    page.locator('#settings-tracking').check();page.keyboard.press('Escape')
    page.locator('#to-tracking').click();assert not page.locator('#settings-tracking').is_checked()
    page.locator('#settings-tracking').check()
    page.evaluate("fixture.settingsConflict=true");page.locator('#settings-save').click()
    page.locator('#settings-error').get_by_text('内容已由其他同事修改',exact=False).wait_for()
    assert page.locator('#settings-tracking').is_checked()
    page.evaluate("fixture.settingsConflict=false");page.locator('#settings-save').click()
    page.locator('#to-tracking-summary').get_by_text('已开启',exact=True).wait_for()
    assert page.evaluate("fixture.settings.personal.signature")=='Demo Support'
    assert page.locator('#editor').input_value()=='Unsaved body goes directly to human send preview.'
    passed('Staff tracking, conflict, Escape and unsaved mail remain available with personal signatures separate')
    page.locator('#settings-close').click()
    assert page.locator('#signature-summary,#outgoing-signature').count()==0
    page.locator('#send').click();page.locator('#confirmation').wait_for()
    final=page.locator('#confirm-body').inner_text()
    assert final==page.locator('#editor').input_value() and 'Ikarao Team' not in final
    page.locator('#cancel').click()
    page.locator('#my-password').click();page.locator('#profile-dialog').wait_for(state='visible')
    assert 'demo.staff' not in page.locator('#profile-info').inner_text() and '共享邮箱' in page.locator('#profile-info').inner_text()
    assert not page.locator('#personal-rights').is_visible()
    page.locator('#profile-rights').click()
    assert page.locator('#profile-back').inner_text()=='' and page.locator('#profile-back').get_attribute('aria-label')=='返回我的账号'
    assert page.locator('#personal-rights').is_visible() and not page.locator('#profile-home').is_visible()
    page.locator('#profile-back').click()
    assert page.locator('#profile-home').is_visible() and page.locator('#profile-dialog').is_visible()
    page.locator('#profile-password').click();page.locator('#cancel-password').click()
    assert page.locator('#profile-home').is_visible()
    assert page.locator('#editor').input_value()=='Unsaved body goes directly to human send preview.'
    assert not page.locator('#manage-users').is_visible()
    page.locator('#profile-edit').click()
    assert page.locator('#identity-form input').count()==1
    page.locator('#identity-name').fill('Example Teammate')
    page.locator('#identity-save').click();page.wait_for_function("document.getElementById('identity-error').textContent.includes('已被使用')")
    assert page.locator('#identity-name').get_attribute('aria-invalid')=='true'
    page.locator('#identity-name').fill('林')
    page.locator('#identity-save').click();page.wait_for_function("document.getElementById('profile-title').textContent==='林'")
    assert page.locator('#profile-title').inner_text()=='林'
    body=page.evaluate("fixture.calls.filter(c=>c.path==='/review/account').at(-1).body")
    assert body=={'name':'林','revision':2}
    assert page.locator('#editor').input_value()=='Unsaved body goes directly to human send preview.'
    page.locator('#profile-rights').click();shot('account-permissions.png');page.keyboard.press('Escape')
    assert page.locator('#profile-home').is_visible();shot('my-account.png')
    passed('Single-field self rename, conflict and back from permissions preserve unsaved draft')
    page.locator('#profile-close').click();page.evaluate("fixtureSetRole('admin')")
    page.evaluate("document.querySelector('.thread').scrollTop=160")
    scroll=page.locator('.thread').evaluate('el=>el.scrollTop')
    page.locator('#open-settings').click()
    for setting in ['#to-signature','#to-tracking','#settings-knowledge','#manage-users']:
        assert page.locator(setting).is_visible()
    page.locator('#to-tracking').click();page.locator('#settings-scope').select_option('company')
    assert not page.locator('#settings-tracking').is_checked()
    page.locator('#settings-tracking').check();page.locator('#settings-save').click()
    page.locator('#directory-home').wait_for()
    assert page.evaluate("fixture.settings.company.signature==='Demo Team' && fixture.settings.company.tracking_default")
    assert page.locator('#to-signature').is_visible() and page.locator('#use-personal').count()==0
    assert page.evaluate("fixture.settings.personal.signature==='Demo Support'")
    page.locator('#settings-back').click()
    page.evaluate("document.getElementById('open-settings').click()")
    page.locator('#directory-home').wait_for()
    page.evaluate("()=>{document.getElementById('settings-close').click();document.getElementById('open-settings').click()}")
    page.locator('#directory-home').wait_for()
    page.locator('#settings-close').click()
    passed('Administrator can change company tracking independently of personal signatures')
    page.locator('#open-settings').click();page.locator('#manage-users').click()
    page.locator('#new-user').click()
    labels=page.locator('#account-form label:visible').all_text_contents()
    assert len(labels)==3 and labels[0]=='姓名' and labels[-1]=='密码'
    assert '重新登录' not in page.locator('#account-form-help').inner_text()
    page.locator('#account-name').fill('Example Teammate');page.locator('#account-password').fill('1234')
    page.locator('#save-account').click();page.wait_for_selector('#account-name[aria-invalid=true]')
    assert '姓名' in page.locator('#account-name-error').inner_text()
    page.locator('#account-name').fill('李');shot('new-account.png')
    page.locator('#save-account').click();page.wait_for_selector('[data-user=demo-created]')
    new=page.evaluate("fixture.calls.filter(c=>c.path==='/review/users'&&c.method==='POST').at(-1).body")
    assert new=={'name':'李','role':'staff','password':'1234'}
    page.locator('[data-user="demo-member"]').click()
    assert '重新登录' in page.locator('#account-form-help').inner_text()
    assert page.locator('#account-password').get_attribute('placeholder')=='留空保留原密码'
    page.locator('#account-name').fill('Renamed Teammate');page.locator('#save-account').click()
    page.wait_for_function("document.getElementById('accounts-list').textContent.includes('Renamed Teammate')")
    assert page.evaluate("fixture.calls.filter(c=>c.path==='/review/users/demo-member').at(-1).body.revision")==1
    page.locator('#close-accounts').click();assert page.locator('#settings-dialog').is_visible()
    page.locator('#settings-close').click()
    assert page.locator('#editor').input_value()=='Unsaved body goes directly to human send preview.'
    assert page.locator('.thread').evaluate('el=>el.scrollTop')==scroll
    passed('Settings > team > member rename/back preserves selected conversation, scroll and unsaved editor')
    page.locator('#open-settings').click();page.locator('#settings-dialog').wait_for(state='visible');page.locator('#settings-knowledge').click()
    page.wait_for_function("document.querySelectorAll('.knowledge-fact').length===3")
    assert page.locator('#knowledge-original').inner_text()=='下载原文件'
    assert '未识别' in page.locator('#knowledge-warnings').inner_text()
    page.locator('[data-knowledge-fact="f-ready"]').click();page.locator('#knowledge-edit-value').fill('Corrected synthetic value')
    page.locator('#knowledge-edit-save').click();page.wait_for_function("document.getElementById('knowledge-facts').textContent.includes('Corrected')")
    page.locator('#knowledge-activate').click();page.wait_for_function("document.getElementById('knowledge-activate').textContent==='停用此资料'")
    page.locator('#knowledge-file').set_input_files({'name':'Synthetic.txt','mimeType':'text/plain','buffer':b'Synthetic data only'})
    page.wait_for_function("document.getElementById('knowledge-upload-status').textContent.includes('资料已读取')")
    assert len(uploads)==1
    page.locator('#knowledge-close').click()
    assert page.locator('#settings-back').get_attribute('aria-label')=='返回当前邮件'
    page.screenshot(path=str(out/'settings-home.png'))
    page.locator('#settings-back').click();assert not page.locator('dialog[open]').count()
    page.locator('#open-settings').click();page.locator('#manage-users').click()
    assert page.locator('#close-accounts').get_attribute('aria-label')=='返回工作台设置'
    page.locator('#team-exit').click();assert not page.locator('dialog[open]').count()
    page.locator('#my-password').click();assert page.locator('#profile-back').get_attribute('aria-label')=='返回当前邮件'
    page.locator('#profile-password').click();page.locator('#cancel-password').click();assert page.locator('#profile-dialog').is_visible()
    page.locator('#profile-back').click();assert not page.locator('dialog[open]').count()
    passed('Role entry controls, personal card and knowledge source/correction/activation/import remain usable')

    page.evaluate("openRow('alpha')");loaded('alex@example.test');details()
    assert page.locator('#knowledge-references img,#knowledge-references script').count()==0
    page.locator('#knowledge-references summary').click()
    assert '<script>' in page.locator('#knowledge-references').inner_text()
    assert '本次起草保留的资料快照' in page.locator('#draft-erp-evidence').inner_text()
    assert 'CANDIDATE-ORDER' not in page.locator('#draft-erp-evidence').text_content()
    assert '领星' not in page.locator('#editor').input_value()
    assert 'MUST-NOT-RENDER' not in erp.text_content()
    assert erp.locator('.erp-order').count()==2
    assert 'SN 关系' in erp.inner_text() and '订单未维护机器 SN' in erp.inner_text()
    assert '硬件版本需核对' in erp.inner_text()
    assert 'DEMO-SKU-X2' in erp.inner_text()
    page.locator('#customer-sources summary').click()
    assert '领星核对' in page.locator('#customer-candidates').inner_text()
    assert 'DEMO-ERP-SN' in page.locator('#customer-candidates').inner_text()
    passed('Provenance/conflicts/ERP state and escaped generation snapshots live only in processing details')

    erp.locator('[data-erp-candidate] summary').click()
    count=page.evaluate("fixture.calls.filter(c=>c.path.includes('/erp-links/')).length")
    erp.locator('[data-erp-action="confirm"]').click()
    assert count==page.evaluate("fixture.calls.filter(c=>c.path.includes('/erp-links/')).length")
    erp.locator('[data-erp-reason]').fill('核实客户凭证和账户归属，仅为合成验收')
    erp.locator('[data-erp-verified]').check();erp.locator('[data-erp-action="confirm"]').click()
    page.wait_for_function("document.querySelectorAll('.erp-order').length===3")
    call=page.evaluate("fixture.calls.filter(c=>c.path.includes('/erp-links/')).at(-1)")
    assert call['body']['email']=='alex@example.test' and call['body']['revision']==4
    assert '退款已批准' not in page.locator('#editor').input_value()
    passed('ERP association still requires independent proof and bound identity/version; no refund approval')

    page.evaluate("fixture.nextErp={...fixture.profiles.alpha.erp,status:'loading'};fixture.erpQueue=[{...fixture.nextErp,status:'ready'}]")
    erp.locator('#customer-erp-refresh').click()
    page.wait_for_function("document.getElementById('customer-erp').textContent.includes('正在核对领星资料')")
    count=page.evaluate("fixture.calls.filter(c=>c.path==='/review/threads/alpha/customer-profile'&&c.method==='GET').length")
    page.wait_for_timeout(250)
    assert count==page.evaluate("fixture.calls.filter(c=>c.path==='/review/threads/alpha/customer-profile'&&c.method==='GET').length")
    page.wait_for_function("document.getElementById('customer-erp').textContent.includes('关联资料已准备')")
    for code,label in [('permission_denied','权限不足'),('rate_limited','请求受限'),('timeout','查询超时'),('unsupported','当前不支持')]:
        page.evaluate("code=>{fixture.nextErp={...fixture.profiles.alpha.erp,status:'failed',error_code:code}}",code)
        erp.locator('#customer-erp-refresh').click()
        page.wait_for_function("label=>document.getElementById('customer-erp').textContent.includes(label)",arg=label)
        assert label not in panel.inner_text()
        assert '资料更新时间' not in panel.inner_text()
    passed('ERP polling stays bounded; failure statuses remain in details without expanding product strip or erasing evidence')

    page.evaluate("fixture.nextErp={...fixture.profiles.alpha.erp,status:'loading'}")
    erp.locator('#customer-erp-refresh').click()
    page.wait_for_function("document.getElementById('customer-erp').textContent.includes('正在核对领星资料')")
    count=page.evaluate("fixture.calls.filter(c=>c.path==='/review/threads/alpha/customer-profile'&&c.method==='GET').length")
    close_details();page.evaluate("openRow('beta')");loaded('blair@example.test');page.wait_for_timeout(1700)
    assert count==page.evaluate("fixture.calls.filter(c=>c.path==='/review/threads/alpha/customer-profile'&&c.method==='GET').length")
    passed('Switching mail cancels scheduled ERP polling and clears prior product record selection')

    # Long hidden evidence never enlarges the default strip. Narrow layout wraps five fields.
    page.evaluate("fixture.profiles.alpha.erp={...fixture.erp,status:'ready'};fixture.profiles.alpha.profile.fields.phone='+1 202 555 0188';fixture.profiles.alpha.profile.product_summary.phone='+1 202 555 0188';fixture.nextErp=null;openRow('alpha')");loaded('alex@example.test')
    page.wait_for_function("document.getElementById('customer-profile-view').textContent.includes('+1 202 555 0188')")
    assert panel.bounding_box()['height']<=100
    for width,height in [(1440,980),(900,700),(390,844)]:
        page.set_viewport_size({'width':width,'height':height})
        page.evaluate("document.getElementById('board').scrollTop=0")
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        assert panel.bounding_box()['height']<155
        assert page.locator('.email-body').first.bounding_box()['y']<430
        if width>760:
            assert page.locator('.original').is_visible() and page.locator('.compose').is_visible()
            assert page.locator('#send').bounding_box()['y']<height
        shot('compact-%d.png'%width)
    page.locator('#send').scroll_into_view_if_needed();shot('mobile-reply.png')
    assert page.locator('#send').bounding_box()['y']<844
    assert not errors,errors
    assert not page.evaluate("fixture.calls.some(c=>c.path.includes('/rewrite')||c.path.includes('/generate')||c.path.endsWith('/send'))")
    passed('1440/900/390 layouts keep original mail visible, retain reply/send access, and have no runtime/model/send calls')
    page.evaluate("""()=>{
      const prev=window.fetch;
      window.fetch=(path,opt)=>{if(path!=='/review/setup'&&path!=='/review/connect')return prev(path,opt);
        fixture.calls.push({path,body:JSON.parse(opt.body)});
        const setup=path==='/review/setup';
        return Promise.resolve({ok:setup,status:setup?200:401,json:async()=>setup?{}:{detail:'姓名或密码错误。'}})};
      setLoginMode(true);document.getElementById('login').showModal()
    }""")
    page.locator('#username').fill('林');page.locator('#password').fill('1234');page.locator('#setup-repeat').fill('1234')
    page.locator('#login-submit').click();page.wait_for_function("document.getElementById('login-title').textContent==='登录客服工作台'")
    assert page.evaluate("fixture.calls.filter(c=>c.path==='/review/setup').at(-1).body")=={'name':'林','password':'1234'}
    page.locator('#password').fill('1234');page.locator('#login-submit').click();page.locator('#legacy-login').wait_for()
    assert page.evaluate("fixture.calls.filter(c=>c.path==='/review/connect').at(-1).body")=={'name':'林','password':'1234'}
    page.locator('#legacy-login').click();page.locator('#username').fill('old.staff');page.locator('#login-submit').click()
    page.wait_for_function("fixture.calls.filter(c=>c.path==='/review/connect').at(-1).body.username==='old.staff'")
    assert page.locator('#login-form input:visible').count()==2 and not errors
    passed('One identity field for setup and login, explicit historical alias uses a separate request after an authentication failure')
    # Only backend-provided, current-inquiry metadata may decorate the model.
    page.set_viewport_size({'width':1440,'height':980})
    page.goto('http://fixture.test/workbench');loaded('alex@example.test')
    chips=page.locator('#consultation-models')
    def sn_reply(serial,models,**metadata):
        page.evaluate("""({serial,models,metadata})=>{
          const {profile,inquiry}=fixture.profiles.alpha;
          profile.product_summary={serial_number:serial};
          profile.product_summary_sources={serial_number:{method:'customer_mail',thread_id:'alpha',message_id:'demo-current'}};
          delete inquiry.sn_color;delete inquiry.sn_conflict;
          Object.assign(inquiry,{models,source:{method:'sn_prefix',message_id:'demo-current',evidence_method:'customer_mail'}},metadata);
          return document.getElementById('customer-retry').onclick()
        }""",dict(serial=serial,models=models,metadata=metadata))
        assert chips.locator('.consultation-chip').all_text_contents()==models
    full=view.locator('.serial-field dd')
    def check_clean_fields():
        assert not panel.locator(
            '.sn-color,.sn-conflict,.consultation-serial,.inline-origin,.customer-origin,'
            '.consultation-chip[title],dd[title]:not(#activation-time[title=""])'
        ).count()
        assert not any(v in panel.inner_text() for v in ('前缀','识别结果','编码','颜色','黑色','金色','客服更正','客户凭证'))
    sn_reply('bkX01-DEMO001',['Break X1'],sn_color='黑色',sn_conflict=False)
    assert chips.inner_text()=='Break X1' and full.inner_text()=='bkX01-DEMO001'
    check_clean_fields()
    sn_reply('SLX1-DEMO002',['Break X1'],sn_color='',sn_conflict=False)
    assert full.inner_text()=='SLX1-DEMO002' and chips.inner_text()=='Break X1'
    page.evaluate("""()=>{
      const previous=window.fetch;
      fixture.restoreActivationFetch=()=>{window.fetch=previous;delete fixture.profiles.alpha.activation_open};
      fixture.profiles.alpha.activation_open=true;
      fixture.activationTrace=[];
      window.fetch=(path,opt)=>{
        if(!new URL(path,location.href).pathname.endsWith('/activation-status'))return previous(path,opt);
        const focus=opt?.method==='POST';
        const ids=focus?JSON.parse(opt.body):Object.fromEntries(new URL(path,location.href).searchParams);
        if(ids.message_id!=='demo-current'||!ids.open_id)throw Error('missing opening or message identity');
        if(!focus&&fixture.activationOpeningId!==ids.open_id)throw Error('poll changed opening identity');
        if(focus)fixture.activationOpeningId=ids.open_id;
        fixture.activationTrace.push(focus?'priority':'poll');
        const activation={status:focus?'pending':'found',first_activated_at:focus?null:'2026-10-11 13:43:10',
                          serial_number:'SLX1-DEMO002',message_id:'demo-current',environment:'production'};
        return Promise.resolve(new Response(JSON.stringify({waiting:focus,activation}),{headers:{'content-type':'application/json'}}));
      }
    }""")
    sn_reply('SLX1-DEMO002',['Break X1'],sn_color='',sn_conflict=False)
    page.wait_for_function("fixture.activationTrace.join(',')==='priority,poll'",timeout=9000)
    page.wait_for_function("document.getElementById('activation-time').textContent==='2026-10-11 13:43:10'")
    page.evaluate("fixture.restoreActivationFetch()")
    passed('Opened pending device claims priority asynchronously and paints its stored activation without reopening')
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha, sn='BKS2a25120801856';
      row.profile.product_summary.serial_number=sn;
      row.profile.product_summary_sources.serial_number={method:'corroborated_prior_serial',value:sn,
        message_id:'demo-past',current_message_id:'demo-current',thread_id:'alpha'};
      return document.getElementById('customer-retry').onclick();
    }""")
    assert full.inner_text()=='BKS2a25120801856'
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha,sn='BKS3b25120800024',mid='demo-current';
      row.profile.product_summary.serial_number=sn;
      row.profile.product_summary_sources.serial_number={method:'stored_activation_binding',
        value:sn,message_id:mid,thread_id:'alpha'};
      row.activation={status:'found',serial_number:sn,message_id:mid,first_activated_at:'2026-06-01 08:22:33',
        environment:'production',restored_subject_snapshot:true};
      return document.getElementById('customer-retry').onclick();
    }""")
    assert full.inner_text()=='BKS3b25120800024'
    assert page.locator('#activation-time').inner_text()=='2026-06-01 08:22:33'
    page.evaluate("delete fixture.profiles.alpha.activation")
    passed('Corroborated historical SN and the exact previously saved activation both render in the original fields')
    sn_reply('BKX2-DEMO003',[])
    assert chips.inner_text()=='—' and full.inner_text()=='BKX2-DEMO003'
    sn_reply('',[],sn_conflict=True)
    assert 'SN 信息有冲突' in warning.text_content() and full.inner_text()=='—'
    passed('Original SN field shows trusted serial without colors, codes or parser labels, keeping warnings in processing details')
    sn_reply('gds02-DEMO004',['Shell S2'],sn_color='金色',sn_conflict=False)
    assert chips.inner_text()=='Shell S2' and full.inner_text()=='gds02-DEMO004'
    check_clean_fields()
    page.locator('#editor').fill('Keep my unsaved reply.')
    page.locator('#customer-edit').click()
    assert page.locator('#customer-product').input_value()=='Shell S2'
    assert page.locator('#customer-serial_number').input_value()=='gds02-DEMO004'
    page.locator('#customer-product').fill('Shell S3')
    page.evaluate("Object.assign(fixture.profiles.alpha.inquiry,{sn_conflict:true,sn_color:''})")
    page.locator('#customer-profile-save').click()
    page.wait_for_function("document.getElementById('customer-conflict-status').textContent.includes('SN 信息有冲突')")
    assert chips.inner_text()=='Shell S3' and full.inner_text()=='—'
    assert page.locator('#editor').input_value()=='Keep my unsaved reply.'
    check_clean_fields()
    saved=page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).at(-1).body")
    assert saved['inquiry']=={'models':['Shell S3'],'revision':1} and saved['fields']=={}
    assert 'sn_color' not in saved and 'sn_conflict' not in saved
    shot('sn-conflict.png')
    page.set_viewport_size({'width':390,'height':860})
    assert 'SN 信息有冲突' in warning.text_content() and page.locator('#customer-edit').is_visible()
    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
    shot('sn-conflict-mobile.png')
    page.set_viewport_size({'width':1440,'height':980})
    page.evaluate("fixture.pendingGet=fixture.hold('/review/threads/alpha/customer-profile');void document.getElementById('customer-retry').onclick()")
    page.wait_for_function('fixture.waiters.has(fixture.pendingGet)')
    page.evaluate("openRow('beta')");loaded('blair@example.test')
    page.evaluate('fixture.release(fixture.pendingGet)');page.wait_for_timeout(70)
    assert chips.inner_text()=='—' and 'BETA-ONLY' in view.inner_text()
    passed('Manual model edit keeps draft and omits derived SN fields, conflict stays in details on mobile and late profile cannot cross threads')
    # A completed image may change only the derived summary, with no draft
    # event or profile revision bump. Never require a new generation for it.
    page.goto('http://fixture.test/workbench?scenario=late-serial')
    loaded('alex@example.test')
    page.get_by_role('button',name='label.png',exact=True).wait_for()
    assert chips.inner_text()=='Ikarao Break X1'
    page.locator('#editor').fill('Please keep this unsaved text.')
    serial='BKX01-DEMO-012345678901234567890123456789'
    page.evaluate("""serial=>{
      fixture.snStart=fixture.calls.length;
      const row=fixture.profiles.alpha;
      row.profile.product_summary={serial_number:serial};row.inquiry.sn_color='黑色';
      row.profile.product_summary_sources.serial_number={thread_id:'alpha',message_id:'demo-current',method:'attachment_ocr',
          reading_status:'read',reading_reliability:'high_confidence_ocr',attachment:'label.png'};
    }""",serial)
    page.wait_for_function("n=>document.querySelector('.serial-field dd')?.textContent===n",arg=serial,timeout=6000)
    assert full.inner_text()==serial and chips.inner_text()=='Ikarao Break X1'
    check_clean_fields()
    assert page.locator('.inbound-reading').inner_text()=='已读取'
    assert page.locator('#editor').input_value()=='Please keep this unsaved text.'
    requests=page.evaluate('fixture.calls.slice(fixture.snStart)')
    photo_calls=[call for call in requests if '/customer-profile' in call['path']]
    assert photo_calls and all(c['method']=='GET' for c in photo_calls),photo_calls
    assert not any('/prepare-reply' in call['path'] for call in requests),requests
    shot('sn-late-photo.png')
    page.set_viewport_size({'width':390,'height':860})
    assert full.is_visible() and full.evaluate("e=>e.parentElement.scrollWidth<=e.parentElement.clientWidth+1")
    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
    shot('sn-late-photo-mobile.png')
    page.set_viewport_size({'width':1440,'height':980})
    page.evaluate("openRow('beta')");loaded('blair@example.test')
    assert serial not in panel.inner_text()
    page.evaluate("openRow('alpha')");loaded('alex@example.test')
    page.wait_for_function("n=>document.querySelector('.serial-field dd')?.textContent===n",arg=serial)
    assert full.inner_text()==serial
    passed('Late same-revision label OCR fills the original SN field without re-drafting, survives narrow layout, switching and reopening')
    page.evaluate("""()=>{
      fixture.profiles.alpha.profile.product_summary_sources.serial_number.thread_id='beta';
      return document.getElementById('customer-retry').onclick()
    }""")
    assert serial not in panel.inner_text()
    page.evaluate("""()=>{
      const p=fixture.profiles.alpha.profile;p.product_summary_sources.serial_number.thread_id='alpha';
      p.ambiguous_fields=['serial_number'];return document.getElementById('customer-retry').onclick()
    }""")
    assert serial not in panel.inner_text() and 'SN 信息有冲突' in warning.text_content()
    page.locator('#customer-edit').click()
    assert page.locator('#customer-serial_number').input_value()==''
    page.locator('#customer-serial_number').fill('BKX1-MANUAL001')
    page.locator('#customer-profile-save').click()
    page.wait_for_function("document.querySelector('.serial-field dd')?.textContent==='BKX1-MANUAL001'")
    assert full.inner_text()=='BKX1-MANUAL001' and '客服更正' not in panel.inner_text()
    assert page.evaluate("fixture.calls.filter(c=>c.method==='PUT'&&c.path.endsWith('/customer-profile')).at(-1).body.fields")=={'serial_number':'BKX1-MANUAL001'}
    passed('Cross-thread and ambiguous SN never populate the editor, manual correction is sent alone and remains visible')
    # A read-complete event received while editing must not clobber the
    # in-place inputs. Cancel later picks up the new label, even on a saved draft.
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;
      row.profile.product_summary={};row.profile.product_summary_sources={};
      row.profile.ambiguous_fields=[];row.inquiry.sn_color='';
      selected.turns.at(-1).attachments=[{filename:'label.png'}];
      selected.attachment_readings=[{message_id:'demo-current',index:0,status:'processing'}];
      showThread(selected);
      return document.getElementById('customer-retry').onclick()
    }""")
    page.locator('#customer-edit').click()
    page.locator('#customer-serial_number').fill('Staff entry in progress')
    page.evaluate("""()=>{
      const p=fixture.profiles.alpha.profile;
      p.product_summary.serial_number='BKX1-PHOTO555';
      p.product_summary_sources.serial_number={method:'attachment_ocr',thread_id:'alpha',message_id:'demo-current',
        attachment:'label.png',reading_status:'read',reading_reliability:'high_confidence_ocr'};
      updateIncomingReadings({...selected,attachment_readings:[{message_id:'demo-current',index:0,status:'read'}]})
    }""")
    page.wait_for_function("document.getElementById('customer-error').textContent.includes('当前编辑保留')",timeout=3500)
    assert page.locator('#customer-serial_number').input_value()=='Staff entry in progress'
    page.locator('#customer-edit-cancel').click()
    page.wait_for_function("document.querySelector('.serial-field dd')?.textContent==='BKX1-PHOTO555'",timeout=3500)
    assert full.inner_text()=='BKX1-PHOTO555'
    passed('A reading completion while editing preserves typed SN, cancel reconciles the new profile without rewriting the draft')
    # Low-confidence image text is only returned in candidates, never promoted
    # from a discarded/foreign clue into the consultation or edit fields.
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;
      row.profile.product_summary={};row.profile.product_summary_sources={};
      row.candidates=[{thread_id:'alpha',message_id:'demo-old',method:'attachment_ocr',reading_reliability:'needs_review',
        field:'serial_number',value:'NOT-A-VERIFIED-LABEL'}];
      return document.getElementById('customer-retry').onclick()
    }""")
    assert '图片中的 SN 待核对' not in warning.text_content() and full.inner_text()=='—'
    page.evaluate("""()=>{
      fixture.profiles.alpha.candidates[0].message_id='demo-current';
      return document.getElementById('customer-retry').onclick()
    }""")
    assert '图片中的 SN 待核对' in warning.text_content() and '待核对' not in panel.inner_text()
    assert 'NOT-A-VERIFIED-LABEL' not in panel.text_content()+page.locator('#customer-candidates').text_content()
    page.locator('#customer-edit').click()
    assert page.locator('#customer-serial_number').input_value()==''
    passed('Only current weak OCR candidates prompt verification and their unverified numbers never fill the consultation or editor')
    page.locator('#customer-edit-cancel').click()
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;
      row.candidates=[];row.inquiry.sn_reading_pending=true;row.inquiry.resolution_status='pending';
      return document.getElementById('customer-retry').onclick()
    }""")
    assert page.locator('#inquiry-pending').inner_text()=='正在读取图片资料…'
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;delete row.inquiry.sn_reading_pending;row.inquiry.resolution_status='resolved';
      row.profile.product_summary_sources.serial_number={method:'attachment_ocr',thread_id:'alpha',message_id:'demo-current',
        reading_status:'read',reading_reliability:'needs_review',attachment:'label.png'};
    }""")
    page.wait_for_function("document.getElementById('customer-conflict-status').textContent.includes('图片中的 SN 待核对')",timeout=5000)
    assert not page.locator('#inquiry-pending').is_visible() and full.inner_text()=='—'
    assert '图片中的 SN 待核对' in warning.text_content() and '待核对' not in panel.inner_text()
    passed('Server photo repair pending resolves into a review-only source without exposing or inventing an SN')
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;
      Object.assign(row.inquiry,{models:['Ikarao Break X1'],sn_color:'黑色',source:{method:'sn_prefix',evidence_method:'attachment_ocr'}});
      row.profile.product_summary={serial_number:'BKX01-DEMO01234',channel:'Amazon',order_number:'DEMO-ORDER-101',phone:'+1 202 555 0100'};
      row.profile.product_summary_sources=Object.fromEntries(Object.keys(row.profile.product_summary).map(key=>
        [key,{thread_id:'alpha',message_id:'demo-current',method:key==='serial_number'?'attachment_ocr':'manual',
              reading_status:'read',reading_reliability:'high_confidence_ocr',attachment:'label.png'}]));
      return document.getElementById('customer-retry').onclick()
    }""")
    assert chips.inner_text()=='Ikarao Break X1'
    assert view.locator('dt').all_text_contents()==['SN','渠道','订单号','电话','激活时间']
    assert view.locator('dd').all_text_contents()==['BKX01-DEMO01234','Amazon','DEMO-ORDER-101','+1 202 555 0100','—']
    check_clean_fields()
    shot('five-fields.png')
    page.locator('#customer-edit').click()
    assert panel.locator('#customer-edit-form > label').all_text_contents()==['咨询设备','SN','订单号','电话']
    assert panel.locator('#customer-channel-label').inner_text()=='渠道'
    assert panel.locator('#purchase-channel-options label').all_text_contents()==['Amazon','Shopify','Walmart','线下']
    assert panel.locator('#purchase-channel-options input[value="Amazon"]').is_checked()
    assert panel.locator('#customer-edit-form input:not([type=checkbox])').evaluate_all("items=>items.map(e=>e.value)")==['Ikarao Break X1','BKX01-DEMO01234','Amazon','DEMO-ORDER-101','+1 202 555 0100']
    check_clean_fields()
    assert panel.locator('#customer-edit-form > label').evaluate_all("""
        rows=>rows.every(e=>{
          const box=e.getBoundingClientRect(), form=e.parentElement.getBoundingClientRect();
          return box.left>=form.left-1 && box.right<=form.right+1 && e.scrollWidth<=e.clientWidth+1;
        })
    """)
    shot('five-fields-edit.png')
    page.locator('#customer-edit-cancel').click()
    passed('View and edit retain exactly model, complete SN, channel, order and phone without inferred color or metadata')
    # The UI uses only scoped backend fields. A campaign rank is not an order.
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;
      row.profile.product_summary={serial_number:'BKX019876543000007',channel:'Indiegogo'};
      row.profile.product_summary_sources.channel={method:'customer_mail',thread_id:'alpha',message_id:'demo-current'};
      row.inquiry.models=['Break X1'];row.inquiry.manual=false;
      selected.subject='Power issue';selected.turns.at(-1).body='I joined the indigogo campaign as the 4th backer. I attached the label.';
      showThread(selected);return document.getElementById('customer-retry').onclick()
    }""")
    for width in (1440,1280,900,390):
        page.set_viewport_size({'width':width,'height':900})
        check_boxes(['Break X1','BKX019876543000007','—','—','—','—'])
        if width>=1280:check_two_rows()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert panel.bounding_box()['height']<=155
        shot('campaign-%d.png'%width)
    page.set_viewport_size({'width':1440,'height':980})
    page.locator('#customer-edit').click()
    assert page.locator('#customer-edit-form input:not([type=checkbox])').evaluate_all('els=>els.map(e=>e.value)')==['Break X1','BKX019876543000007','','','']
    page.locator('#customer-edit-cancel').click()
    passed('Five identical boxes keep unknown campaign channel empty and preserve full serial at four widths with no order, phone or backer rank inferred')
    # Use the trusted channel and order independently. Do not infer a channel
    # in the browser from an order-shaped string or an unrelated form field.
    page.evaluate("""()=>{
      const row=fixture.profiles.alpha;
      row.inquiry.models=['Break X2'];
      row.profile.product_summary={channel:'Amazon',order_number:'123-4567890-1234567'};
      row.profile.product_summary_sources=Object.fromEntries(['channel','order_number'].map(key=>[key,
        {method:'customer_mail',thread_id:'alpha',message_id:'demo-current'}]));
      selected.subject='Re: Defective product';selected.turns.at(-1).body='My Break X2 needs help. Amazon Order # 123-4567890-1234567';
      showThread(selected);return document.getElementById('customer-retry').onclick()
    }""")
    for width in (1440,1280,900,390):
        page.set_viewport_size({'width':width,'height':900})
        check_boxes(['Break X2','—','Amazon','123-4567890-1234567','—','—'])
        if width>=1280:check_two_rows()
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert page.locator('#customer-edit').is_visible()
        assert page.locator('.email-body').first.evaluate('e=>e.getBoundingClientRect().top<innerHeight')
        shot('amazon-two-rows-%d.png'%width)
    page.set_viewport_size({'width':1440,'height':980})
    page.locator('#customer-edit').click()
    assert page.locator('#customer-edit-form input:not([type=checkbox])').evaluate_all('els=>els.map(e=>e.value)')==['Break X2','','Amazon','123-4567890-1234567','']
    page.locator('#customer-edit-cancel').click()
    check_two_rows()
    passed('Desktop places model, SN, channel and edit on the first row, order and phone on the second, with the same five edit fields')
    exercise_learning(page,passed,shot)
    assert not errors,errors
(out/'ui-check-results.json').write_text(json.dumps({'checks':checks,'preview':str(preview),'errors':errors},ensure_ascii=False,indent=2))
print('Passed %d checks; preview: %s'%(len(checks),preview))
