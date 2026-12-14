"""Exercise draft persistence with production UI code and synthetic Gmail responses."""
import argparse
from pathlib import Path
from browser_fixture import synthetic_page, open_reply_options

parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True)
out = Path(parser.parse_args().output).resolve()
out.mkdir(parents=True, exist_ok=True)
root = Path(__file__).resolve().parents[1]
html = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text())
fixtures = '\n'.join((root/'tests'/f).read_text() for f in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
boot = """
async function autosaveFixture(){
  await bootFastInbox();
  const base=window.fetch,ok=data=>new Response(JSON.stringify(data)),entry=fixture.inbox[1];
  fixture.writes=[];fixture.creates=[];fixture.attempts=0;
  fixture.rate=false;fixture.conflict=false;
  const remote=new Map();
  window.fetch=async(path,opt={})=>{
    const method=opt.method||'GET',p=path.split('?')[0],data=JSON.parse(opt.body||'{}');
    if(p.endsWith('/send'))throw Error('Sending forbidden');
    if(p==='/review/channels')return ok({channels:[{id:'official',available:true,can_compose:true,can_send:true,mailbox:status.mailbox}]});
    if(p.startsWith('/review/working-text/'))return ok(method==='DELETE'?{removed:true}:{edit_id:data.edit_id});
    if(p.endsWith('/compose/drafts')){
      if(data.to==='incomplete'){fixture.invalidRequest=data.request_id;return new Response('{"detail":"地址不完整"}',{status:422})}
      fixture.creates.push(data);const view={...data,id:'compose1',thread_id:'new1',new_mail:true,revision:'c1',thread_revision:'t1',editor_body:data.body};
      remote.set(view.id,view);return ok({draft:view});
    }
    if(method==='PUT'&&p.startsWith('/review/drafts/')){
      const id=p.split('/').pop();fixture.attempts++;
      if(opt.headers['X-Workbench-Actor']!==status.user.id)throw Error('Missing author binding');
      if(fixture.rate)return new Response('{"detail":"模拟限流"}',{status:429,headers:{'Retry-After':'2'}});
      if(fixture.conflict)return new Response('{"detail":"服务器版本已变化"}',{status:409});
      fixture.writes.push({id,data});
      if(fixture.holdAutosave)await new Promise(resolve=>{fixture.savingHeld=true;fixture.release=resolve});
      const current=remote.get(id)||{...entry.thread,id,to:entry.email};
      const v={...current,...data,revision:'v'+fixture.writes.length,body:data.body,editor_body:data.body,reply_body:data.body};
      remote.set(id,v);return ok(v);
    }
    if(p.endsWith('/prepare-reply')&&p.includes('case02')&&remote.has('d-case02'))return ok({status:'ready',draft:remote.get('d-case02')});
    if(p.endsWith('/composer'))return ok({tracking:true,uploads:[],staged_uploads:[]});
    return base(path,opt);
  };
  await mailToolsStart();await openRow('case02');window.testReady=true;
}
"""
html=html.replace('<script nonce="__NONCE__">','<script>'+fixtures.replace('</script>',r'<\/script>')+boot+'</script><script>',1)
html=html.replace('\ninit();','\nautosaveFixture();')
with synthetic_page(out, viewport={'width':1440,'height':900}) as page:
    errors=[];uploads=[]
    page.on('pageerror',lambda exc:errors.append(str(exc)))
    def route(req):
        if req.request.url=='https://fixture.test/workbench':
            return req.fulfill(content_type='text/html',body=html)
        if '/uploads?filename=' in req.request.url:
            uploads.append((req.request.headers.get('x-workbench-actor'),req.request.headers.get('x-upload-request'),req.request.post_data_buffer))
            return req.fulfill(json=dict(id='file1',filename='offline.txt',size=4))
        return req.abort()
    page.route('**/*',route)
    page.set_default_timeout(25000)
    page.clock.install()
    page.goto('https://fixture.test/workbench')
    wait=page.wait_for_function
    wait("window.testReady&&selected?.id==='d-case02'&&!document.querySelector('#track-mail').disabled")
    page.wait_for_timeout(1200)
    assert page.evaluate('fixture.attempts')==0
    print('PASS Untouched default tracking performs zero writes')
    page.evaluate('fixture.holdAutosave=true')
    page.fill('#editor','Typed once')
    wait("fixture.savingHeld===true")
    page.fill('#editor','Typed while saving')
    page.evaluate('fixture.holdAutosave=false;fixture.release()')
    wait("fixture.writes.length===2 && document.querySelector('#save-state').textContent.includes('已同步')")
    assert page.input_value('#editor')=='Typed while saving'
    assert page.evaluate("fixture.writes[1].data.revision==='v1'")
    print('PASS An old acknowledgement advances only the revision and preserves later input')
    page.evaluate('fixture.rate=true')
    page.fill('#editor','Protected during 429')
    wait("document.querySelector('#save-state').textContent.includes('将自动重试')")
    page.evaluate('fixture.rate=false')
    page.clock.fast_forward(5000)
    wait("fixture.writes.at(-1).data.body==='Protected during 429'")
    print('PASS Retry-After resumes the same draft')
    page.context.set_offline(True)
    page.fill('#editor','Offline edited in browser')
    open_reply_options(page)
    page.locator('#track-mail').uncheck()
    page.click('#options-toggle')
    page.click('#reply-copies');page.fill('#cc','copy@example.test');page.fill('#bcc','blind@example.test')
    page.set_input_files('#upload-input',dict(name='offline.txt',mimeType='text/plain',buffer=b'Test'))
    wait("Object.keys(localStorage).some(k=>k.startsWith('ikarao.')&&JSON.parse(localStorage[k]).files?.some(f=>f.local))")
    assert not uploads
    page.locator('#draft-list [data-id=case20]').click()
    wait("selected?.id==='d-case20'")
    page.locator('#draft-list [data-id=case02]').click()
    wait("document.querySelector('#editor').value==='Offline edited in browser'")
    assert page.input_value('#bcc')=='blind@example.test'
    page.context.set_offline(False)
    wait("fixture.writes.at(-1).data.upload_ids?.includes('file1')")
    value=page.evaluate('fixture.writes.at(-1).data')
    assert not value['tracking'] and value['cc']=='copy@example.test' and value['bcc']=='blind@example.test'
    assert len(uploads)==1 and uploads[0][0]=='demo-staff' and uploads[0][1] and uploads[0][2]==b'Test'
    print('PASS Offline body, CC, BCC, tracking and actual file bytes survive switching and upload once')
    page.click('#new-mail')
    page.fill('#write-body','Compose offline');page.fill('#write-subject','Synthetic subject')
    wait("document.querySelector('#write-note').textContent.includes('已保存到工作台')")
    page.click('#write-close');page.reload();wait('window.testReady')
    page.click('#new-mail')
    assert page.input_value('#write-body')=='Compose offline' and page.input_value('#write-subject')=='Synthetic subject'
    page.fill('#write-to','incomplete')
    wait("fixture.invalidRequest && document.querySelector('#write-note').textContent.includes('已保存到工作台')")
    page.fill('#write-to','recipient@example.test')
    wait("fixture.creates.length===1 && fixture.writes.some(w=>w.id==='compose1')")
    page.fill('#write-body','New revision')
    try:
        wait("fixture.writes.at(-1).data.body==='New revision'")
    except Exception:
        print('Synthetic compose diagnostic',page.evaluate("({ui:$('write-note').textContent,requests:fixture.writes.map(w=>[w.id,w.data.body]),records:Object.keys(localStorage).map(k=>{const r=JSON.parse(localStorage[k]);return [r.pending,r.paused,r.message,r.draft?.revision,r.fields.body,r.fields.to]})})"),errors)
        raise
    assert page.evaluate('fixture.creates.length===1 && fixture.creates[0].request_id===fixture.invalidRequest')
    page.click('#write-close')
    print('PASS Partial new message restores after reload and binds once when a recipient is available')
    page.evaluate('fixture.conflict=true')
    page.fill('#editor','Local version after independent edit')
    wait("document.querySelector('#save-state').textContent.includes('服务器版本已变化')")
    n=page.evaluate('fixture.attempts');page.wait_for_timeout(1400)
    assert page.evaluate('fixture.attempts')==n
    assert page.input_value('#editor')=='Local version after independent edit'
    assert not errors, errors
    print('PASS Cloud conflict retains local text, no automatic overwrite or send')
