"""Offline Chrome: current inbox, managed signatures and independent new message review."""
import argparse
import sys
from pathlib import Path
from browser_fixture import synthetic_page, open_reply_options

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from app.customer_inquiry import product_summary
parser=argparse.ArgumentParser()
parser.add_argument('--output',required=True)
out=Path(parser.parse_args().output).resolve()
out.mkdir(exist_ok=True,parents=True)
html=(root/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
fixtures='\n'.join((root/'tests'/f).read_text() for f in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
html=html.replace('<script nonce="__NONCE__">','<script>'+fixtures.replace('</script>',r'<\/script>')+'</script><script>',1)
html=html.replace('\ninit();','\nbootFastInbox();')
errors=[]
with synthetic_page(out,viewport={'width':1440,'height':900},timezone_id='Asia/Shanghai') as page:
    page.set_default_timeout(5000)
    page.on('pageerror',lambda e:errors.append(str(e)))
    def offline(r):
        if r.request.url=='https://fixture.test/workbench':
            r.fulfill(content_type='text/html',body=html)
        elif r.request.url.startswith('https://fixture.test/review/drafts/new-demo/uploads?'):
            r.fulfill(json={'filename':'example.txt','size':5,'id':'demo-file'})
        else:
            r.abort()
    page.route('**/*',offline)
    page.goto('https://fixture.test/workbench')
    js,wait,loc=page.evaluate,page.wait_for_function,page.locator
    def click(id):loc('#'+id).click()
    def shot(name):page.screenshot(path=str(out/(name+'.png')))
    wait("selected?.thread_id==='case01'&&!selected.fromList")
    # Run the live parser locally so a new evidence method cannot be silently filtered by the UI.
    view={'thread_id':'case02','subject':'Display problem · BKX2d90123456','turns':[{'id':'message02','sender':'case02@example.test','body':'The screen is dim.'}]}
    def summary(data):
        values,ambiguous,sources=product_summary(data,'case02@example.test',{'models':['Break X2'],'latest_message_id':'message02','relevant_facts':[]},{},'support@example.test',True)
        return dict(summary_scope='current_inquiry',product_summary=values,ambiguous_fields=ambiguous,product_summary_sources=sources)
    title=summary(view)
    assert title['product_summary_sources']['serial_number']['method']=='customer_subject'
    photo=summary({**view,'subject':'Display problem','attachment_readings':[{'message_id':'message02','status':'read','text':'Serial Number: BKX2d90123457','confidence':0.99,'filename':'synthetic.jpg'}]})
    assert photo['product_summary']['serial_number']=='BKX2d90123457'
    js(r"""async title=>{
      const base=window.fetch;
      fixture.operations=[];
      const v=fixture.inbox[1],mid=v.thread.latest_customer_message_id;
      v.thread.subject='Display problem · BKX2d90123456';
      v.flags={editor_body:'This is the original answer.',can_send:true,channel:'official'};
      v.body='This is the original answer.\n\nBest regards,\nIkarao Team';
      v.inquiry={models:['Break X2'],latest_message_id:mid};
      v.profile=title;
      fixture.settings.personal.signature='My Team';
      fixture.out={id:'new-demo',thread_id:'new-thread',new_mail:true,outgoing_channel:'official',revision:'r1',thread_revision:'t1'};
      window.fetch=async(url,opt={})=>{
        const path=url.split('?')[0],data=JSON.parse(opt.body||'{}'),method=opt.method||'GET';
        fixture.operations.push({url,path,data,method});
        const ok=value=>new Response(JSON.stringify(value));
        if(path==='/review/channels')return ok({channels:[{id:'official',available:true,can_compose:true,can_send:!fixture.noSend,mailbox:'support@example.test'},{id:'amazon',available:false},{id:'shopify',available:false}],ai_available:true});
        if(path==='/review/mailbox'){
          const value=await (await base(url,opt)).json();
          for(const [index,row] of value.threads.entries())Object.assign(row,{channel:'official',channel_label:'官网邮箱',customer_received_ms:Date.UTC(2026,11,8,9,index)});
          if(url.includes('sort=newest'))value.threads.reverse();
          return ok(value);
        }
        if(path==='/review/compose/assist')return ok({editor_body:'Een nieuw concept.'});
        if(path==='/review/compose/drafts')return ok({draft:{...fixture.out,...data,editor_body:data.body}});
        if(path==='/review/drafts/new-demo'&&method==='PUT')return ok({...fixture.out,...data,revision:'r2',editor_body:data.body});
        if(path.endsWith('/prepare-send')){
          const sig=fixture.settings.personal.signature;
          const d=path.includes('new-demo')?fixture.out:selected;
          return ok({token:'fake',mailbox:status.mailbox,draft:{...d,...data,reply_body:data.body+(sig?'\n\n'+sig:''),attachments:data.upload_ids?.length?[{filename:'example.txt'}]:[]}});
        }
        if(path.endsWith('/send'))throw Error('Sending forbidden');
        return base(url,opt);
      };
      await mailToolsStart();await load();
    }""",title)
    assert loc('#mail-channel').is_hidden() and loc('#mail-sort').inner_text()=='最新在前 ↓'
    assert loc('#draft-list .draft').first.get_attribute('data-id')=='case20'
    for sort in ('oldest','newest'):
        loc('#mail-sort').click()
        wait("s=>!paging&&fixture.operations.filter(c=>c.path==='/review/mailbox').at(-1).url.includes('sort='+s)",arg=sort)
        assert loc('#draft-list .draft').first.get_attribute('data-id')==('case01' if sort=='oldest' else 'case20')
    assert '12/08 17:01' in loc('[data-id=case02] time').inner_text()
    # Existing Gmail text can differ from the generated draft. Preserve it verbatim,
    # warn on language, and do not duplicate an existing closing in the editor.
    from app.reply_quality import review_quality
    from app.reply_format import format_reply, generated_content
    subject='Re: Order #IKA9088 confirmed'
    turns=[dict(id='message04',sender='case04@example.test',subject=subject,
                body='Please cancel the order before it ships. I selected the wrong item.\n\nOn Monday, Shop wrote:\n> Order #IKA9088 confirmed')]
    inquiry=dict(models=[],latest_message_id='message04',relevant_facts=[])
    values,ambiguous,sources=product_summary(dict(thread_id='case04',subject=subject,turns=turns),
                'case04@example.test',inquiry,{},'support@example.test',True)
    assert values.get('order_number')=='IKA9088',values
    profile=dict(summary_scope='current_inquiry',product_summary=values,ambiguous_fields=ambiguous,product_summary_sources=sources)
    old='您好，\n\n已收到您取消订单的请求，需要先核实订单状态。\n\n此致，\nIkarao团队'
    new=format_reply(generated_content('We received your cancellation request. We will check the order status first.'),{},'en')
    def quality(text):
        return dict(review_quality(dict(body=text,turns=turns),'auto'),editor_body=text)
    js("""([turns,profile,inquiry,flags,rewrite])=>{
        const v=fixture.inbox[3];
        Object.assign(v.thread,{subject:turns[0].subject,turns});
        Object.assign(v,{profile,inquiry,flags,body:flags.editor_body,rewrite});
    }""",[turns,profile,inquiry,quality(old),dict(quality(new),body=new)])
    loc('[data-id=case04]').click()
    wait("selected?.id==='d-case04'&&!$('rewrite').disabled")
    wait("$('customer-profile-view').innerText.includes('IKA9088')")
    assert loc('#editor').input_value()==old and loc('#reply-signature').is_hidden()
    assert loc('#reply-language-warning').is_visible() and loc('#reply-language').input_value()=='auto'
    assert '英语' in loc('#reply-language-auto').text_content()
    shot('cancel-order-existing')
    open_reply_options(page)
    click('rewrite')
    loc('#rewrite-preview').wait_for()
    assert loc('#editor').input_value()==old
    assert js("fixture.operations.filter(c=>c.path.endsWith('/rewrite-jobs')).at(-1).data.reply_language==='auto'")
    click('rewrite-apply')
    assert loc('#editor').input_value()==new and loc('#reply-signature').inner_text()=='My Team'
    assert not loc('#reply-language-warning').is_visible()
    shot('cancel-order-adopted')
    print('PASS title-only order, existing Chinese text and single closing, explicit adoption of English rewrite')
    loc('[data-id=case02]').click()
    wait("selected?.id==='d-case02'&&!$('send').disabled")
    assert loc('#editor').input_value()=='This is the original answer.'
    assert loc('#reply-signature').inner_text()=='My Team'
    assert 'BKX2d90123456' in loc('#customer-profile-view').inner_text()
    assert loc('#activation-status').text_content()==''
    print('PASS server order parameters, customer date, five-field SN, only official mailbox, no simulated integration')
    loc('#editor').fill('Unsaved manual reply')
    signature='BeSt regards,  \n\nTéam <demo>\nSupport'
    def change_signature(sig):
        open_reply_options(page)
        click('edit-signature')
        loc('#settings-signature').fill(sig)
        assert loc('#signature-live').text_content().endswith(sig)
        if sig:shot('signature')
        click('settings-save')
        loc('#directory-home').wait_for()
        click('settings-close')
    change_signature(signature)
    assert loc('#reply-signature').text_content()==signature and loc('#editor').input_value()=='Unsaved manual reply'
    shot('inbox')
    js("photo=>{fixture.inbox[1].profile=photo;$('customer-retry').click()}",photo)
    wait("$('customer-profile-view').innerText.includes('BKX2d90123457')")
    assert loc('#editor').input_value()=='Unsaved manual reply'
    print('PASS Actual subject and image extraction reach the same SN field and do not replace editor text')
    click('send')
    loc('#confirmation').wait_for()
    assert loc('#confirm-body').text_content()=='Unsaved manual reply\n\n'+signature
    assert js("fixture.operations.filter(c=>c.path.endsWith('/prepare-send')).at(-1).data.signature_revision===2")
    click('cancel')
    change_signature('')
    assert loc('#reply-signature').is_hidden()
    click('send')
    loc('#confirmation').wait_for()
    assert loc('#confirm-body').text_content()=='Unsaved manual reply'
    click('cancel')
    change_signature(signature)
    print('PASS exact plain text, case, spaces and line breaks; blank removes signature; original reply stays editable')
    click('new-mail')
    assert loc('#write-channel option').count()==1
    loc('#write-to').fill('recipient@example.test')
    click('write-cc-toggle')
    loc('#write-cc').fill('copy@example.test')
    loc('#write-subject').fill('Synthetic note')
    loc('#write-body').fill('Handwritten introduction')
    loc('#write-language').select_option('nl')
    click('write-assist')
    loc('#assist-result').wait_for()
    assert loc('#write-body').input_value()=='Handwritten introduction'
    click('assist-use')
    assert loc('#write-body').input_value()=='Een nieuw concept.'
    assert js("fixture.operations.filter(c=>c.path.endsWith('/assist')).at(-1).data.reply_language==='nl'")
    shot('compose')
    loc('#write-file').set_input_files({'name':'example.txt','mimeType':'text/plain','buffer':b'hello'})
    loc('[data-write-remove]').wait_for()
    loc('#write-cc').fill('')
    click('write-save')
    wait("$('write-note').innerText.includes('已保存')")
    assert js("fixture.operations.filter(c=>c.path==='/review/compose/drafts').length===1")
    assert js("fixture.operations.filter(c=>c.path==='/review/drafts/new-demo').at(-1).data.cc===''")
    loc('#write-body').fill('Manual update for the final preview')
    click('write-preview')
    loc('#write-review').wait_for()
    assert loc('#write-final-body').text_content()=='Manual update for the final preview\n\n'+signature
    assert 'example.txt' in loc('#write-summary').inner_text()
    assert loc('#write-send').is_disabled()
    click('write-approved')
    assert loc('#write-send').is_enabled()
    shot('review')
    click('write-back');click('write-close')
    assert loc('#editor').input_value()=='Unsaved manual reply'
    click('new-mail')
    assert loc('#write-body').input_value()=='Manual update for the final preview'
    js("async()=>{fixture.noSend=true;await mailToolsStart()}")
    assert loc('#write-preview').is_disabled() and loc('#send').is_disabled()
    assert not js("fixture.operations.some(c=>c.path.endsWith('/send')||c.path.includes('phone-sync'))")
    assert not errors,errors
    print('PASS separate new compose, AI adoption, upload and update with same ID, CC clear, final consent, disabled sending')
