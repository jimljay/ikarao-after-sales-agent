"""Offline workbench reliability regressions. No network, real users, or mail transport."""
import argparse
from pathlib import Path
from browser_fixture import synthetic_page

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True)
out = Path(parser.parse_args().output).resolve()
out.mkdir(exist_ok=True, parents=True)
html = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text())
fixtures = '\n'.join((root/'tests'/f).read_text() for f in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
html = html.replace('<script nonce="__NONCE__">','<script>'+fixtures.replace('</script>',r'<\/script>')+'</script><script>',1)
html = html.replace('\ninit();','\nbootFastInbox();')
errors = []
with synthetic_page(out, viewport={'width':1440,'height':900}) as page:
    page.set_default_timeout(4500)
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route('**/*', lambda r: r.fulfill(content_type='text/html',body=html)
               if r.request.url.split('#')[0]=='http://fixture.test/workbench' else r.abort())
    page.goto('http://fixture.test/workbench#attachments')
    loc, js, wait = page.locator, page.evaluate, page.wait_for_function
    wait("selected?.id==='d-case02'&&!document.getElementById('send').disabled")
    js("""()=>{
      const base=window.fetch;
      fixture.confirms=0;fixture.checks=0;
      window.fetch=async (url,options={})=>{
        if(url.endsWith('/send')){
          fixture.confirms++;
          if(fixture.sendError==='offline')throw Error('offline');
          return new Response(JSON.stringify({detail:'synthetic rejection'}),{status:409,headers:{'X-Send-State':fixture.sendError}});
        }
        if(url.endsWith('/send-status')){
          if(options.method!=='GET')throw Error('read-only check required');
          fixture.checks++;
          return new Response(JSON.stringify({state:fixture.receipt}));
        }
        return base(url,options);
      }
    }""")
    def preview():
        loc('#send').click()
        loc('#approved').check()
    def confirm(state):
        preview()
        js("s=>{fixture.sendError=s;const b=document.getElementById('final-send');b.click();b.click()}",state)
        wait("!busy&&!document.getElementById('confirmation').open")
    loc('#editor').fill('Synthetic unsaved reply')
    for mutation, undo in [("status.user.id='other'","status.user.id='demo-staff'"),
                           ("selected.revision='updated'","selected.revision='rev-case02'"),
                           ("$('editor').value='changed'","$('editor').value='Synthetic unsaved reply'")]:
        preview()
        js(mutation+";$('final-send').click();"+undo)
        assert js('fixture.confirms')==0
    print('PASS Preview bound to actor, revision and text')
    for index, state in enumerate(('expired','changed','forbidden','blocked','offline'),1):
        confirm(state)
        assert js('fixture.confirms')==index and loc('#editor').input_value()=='Synthetic unsaved reply'
        assert loc('#delivery-state').is_visible()
    assert loc('#send').is_hidden() and loc('#verify-send').is_visible()
    page.screenshot(path=str(out/'unknown.png'))
    print('PASS Rejection allows fresh review, timeout blocks retry, double confirmation consumes one token')
    for state in ('idle','ready','sending','unknown','blocked'):
        js('s=>fixture.receipt=s',state)
        loc('#verify-send').click()
        wait('!busy')
        assert loc('#send').is_visible()==(state=='blocked')
    confirm('unknown')
    js("fixture.receipt='sent'")
    loc('#verify-send').click()
    wait('!busy')
    assert js('fixture.confirms===6&&fixture.checks===6')
    assert loc('#send').is_hidden() and loc('#verify-send').is_hidden()
    print('PASS Only read-only checks for uncertain attempts, recorded success stays locked')
    assert not errors, errors
    js("""()=>{
      fixture.colleague=true;
      fixture.staged={'d-case20':[{id:'stage-demo',filename:'proof-example.pdf',size:1024,mode:'attachment'}]};
      const previous=window.fetch;
      window.fetch=async(url,opt={})=>{
        if((url==='/review/drafts/d-case20'&&opt.method==='PUT')||url==='/review/uploads/stage-demo'){
          if(opt.method==='DELETE')fixture.deletes=(fixture.deletes||0)+1;
          else fixture.payload=JSON.parse(opt.body);
          await new Promise(resolve=>fixture.resume=resolve);
          return new Response(JSON.stringify({detail:'模拟版本冲突'}),{status:409});
        }
        return previous(url,opt);
      }
    }""")
    loc('[data-id=case20]').click()
    loc('#colleague').wait_for()
    assert loc('#editor').is_editable()
    loc('[data-restore-upload]').wait_for()
    assert loc('[data-upload-remove]').count()==0
    loc('[data-restore-upload]').click()
    assert js("dirty()")
    loc('#editor').fill('Keep on conflict')
    loc('#save').click()
    wait('!!fixture.payload')
    assert js('fixture.payload.upload_ids')==['stage-demo']
    assert loc('[data-upload-remove]').is_disabled()
    js("document.querySelector('[data-upload-remove]').click();fixture.resume()")
    wait('!savePromise')
    assert js('!fixture.deletes&&dirty()')
    assert loc('#editor').input_value()=='Keep on conflict'
    assert loc('[data-upload-remove]').count()==1
    loc('[data-upload-remove]').click()
    wait("fixture.deletes===1")
    assert loc('#save').is_disabled() and loc('#send').is_disabled()
    js('fixture.resume()')
    wait("!$('save').disabled")
    assert loc('[data-upload-remove]').count()==1
    print('PASS Explicit staged-file recovery, mutual exclusion and retention after two 409 responses')
    loc('#customer-edit').click()
    loc('#customer-phone').fill('TEST-ONLY')
    loc('#refresh').click()
    wait('!paging')
    loc('[data-id=case20]').click()
    loc('[data-tab=drafts]:visible').first.click()
    wait('!paging')
    assert loc('#customer-phone').input_value()=='TEST-ONLY'
    assert loc('#editor').input_value()=='Keep on conflict' and loc('[data-upload-remove]').count()==1
    assert js("!window.dispatchEvent(new Event('beforeunload',{cancelable:true}))")
    page.screenshot(path=str(out/'retained.png'))
    print('PASS Refresh, reselect and sidebar preserve draft, attachment IDs and profile form')
    loc('#customer-edit-cancel').click()
    js("fixture.colleague=false")
    loc('[data-id=case03]').click()
    wait("selected?.thread_id==='case03'&&!selected.fromList")
    assert loc('#colleague').is_hidden()
    assert js("fixture.presenceCalls.some(c=>c.path.endsWith('/message20/presence')&&c.body.release)")
    assert not js('dirty()')
    loc('#editor').fill('Unsaved provisional')
    assert js("dirty()&&!window.dispatchEvent(new Event('beforeunload',{cancelable:true}))")
    loc('#skip-reply').click()
    loc('#cancel-skip').click()
    assert not js("fixture.calls.some(c=>c.path.endsWith('/disposition'))")
    loc('[data-id=case03]').click()
    assert loc('#editor').input_value().startswith('Unsaved provisional')
    assert js("dirty()")
    print('PASS Presence follows the message. Unbound text is dirty and skip can be cancelled before any write')
    assert not errors, errors
    js("""()=>{
      const previous=window.fetch;
      fixture.verifications=0;fixture.prepares=0;
      window.fetch=async(url,opt={})=>{
        const thread=fixture.inbox[3].thread;
        if(url==='/review/threads/case04/prepare-reply'){
          fixture.prepares++;
          if(fixture.recreate)return previous(url,opt);
          return new Response(JSON.stringify({status:'preparing',thread,verification_required:true,
            provisional:{message_id:'message04',draft_id:'old-04',source:fixture.source||'generated',body:'Local snapshot only'}}));
        }
        if(url.startsWith('/review/threads/case04/verified-draft?')){
          if(opt.method!=='GET'||!url.endsWith('message_id=message04'))throw Error('Invalid verification');
          fixture.verifications++;
          const kind=await new Promise(resolve=>fixture.finishCheck=resolve);
          if(kind==='failure')throw Error('Synthetic offline');
          if(kind==='missing'){fixture.recreate=true;return new Response(JSON.stringify({status:'missing'}))}
          return new Response(JSON.stringify({status:'ready',draft:{...thread,id:'d-case04',revision:'live',stale:false,
            turns:kind==='mismatch'?[{id:'other-turn'}]:thread.turns,body:'Verified live version',to:'case04@example.test'}}));
        }
        return previous(url,opt);
      }
    }""")
    loc('[data-id=case04]').click()
    wait('fixture.verifications===1')
    assert loc('#editor').input_value()=='Local snapshot only' and not loc('#editor').is_editable()
    assert all(loc('#'+b).is_disabled() for b in ['save','send','rewrite','add-upload'])
    js('save();prepareSend()')
    assert not js("fixture.calls.some(c=>c.path.endsWith('/manual-draft'))")
    page.screenshot(path=str(out/'verification.png'))
    for index, failure in enumerate(['failure','mismatch'],2):
        js('value=>fixture.finishCheck(value)',failure)
        loc('#verify-draft').click()
        wait('n=>fixture.verifications===n',arg=index)
        assert js('fixture.prepares===1') and not loc('#editor').is_editable()
    js("fixture.finishCheck('ready')")
    wait("selected?.revision==='live'&&!$('send').disabled")
    assert loc('#editor').input_value()=='Verified live version' and loc('#editor').is_editable()
    print('PASS Generated snapshot read-only, timeout and wrong parent retry GET only, current Gmail body wins')
    loc('[data-id=case03]').click()
    js("fixture.source='last_saved'")
    loc('[data-id=case04]').click()
    wait('fixture.verifications===4')
    loc('[data-id=case03]').click()
    wait("selected?.thread_id==='case03'")
    js("fixture.finishCheck('ready')")
    loc('#editor').fill('Do not replace')
    wait("!selected.fromList")
    assert loc('#editor').input_value().startswith('Do not replace')
    loc('[data-id=case04]').click()
    wait('fixture.verifications===5')
    js("fixture.finishCheck('missing')")
    wait("fixture.prepares===4&&selected?.thread_id==='case04'&&!selected.verifying&&!selected.fromList")
    assert loc('#editor').is_editable() and loc('#editor').input_value()==''
    print('PASS Delayed verification cannot cross threads. Only an explicit missing draft allows another prepare')
    assert not errors, errors
