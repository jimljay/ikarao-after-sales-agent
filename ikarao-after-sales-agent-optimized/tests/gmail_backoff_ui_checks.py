"""Real offline workbench, synthetic threads, controlled responses and HTTP 429."""
import argparse
import base64
from pathlib import Path
from browser_fixture import synthetic_page

root=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser()
parser.add_argument('--output',type=Path,required=True)
out=parser.parse_args().output.resolve()
out.mkdir(exist_ok=True,parents=True)
fixtures='\n'.join((root/'tests'/x).read_text() for x in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
html=(root/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
html=html.replace('<script nonce="__NONCE__">','<script>'+fixtures.replace('</script>',r'<\/script>')+'</script><script>',1).replace('\ninit();','\nbootFastInbox();')
url='https://fixture.test/workbench'
photo='/review/threads/case05/messages/message05/attachments/0'
binary=[]
errors=[]

def offline(route):
    if route.request.url==url:
        return route.fulfill(content_type='text/html',body=html)
    if route.request.url=='https://fixture.test'+photo:
        binary.append(photo)
        return route.fulfill(content_type='image/png',body=base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='))
    errors.append('Unexpected resource')
    route.abort()

with synthetic_page(out,viewport=dict(width=1440,height=900)) as page:
    page.set_default_timeout(6000)
    js,wait,loc=page.evaluate,page.wait_for_function,page.locator
    page.clock.install()
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.route('**/*',offline)
    page.goto(url)
    wait("selected?.thread_id==='case01'&&!selected.fromList")
    js("""()=>{
      const base=window.fetch;
      window.ops=[];window.blocks={};
      window.hold=r=>{let done;const gate=new Promise(ok=>done=ok);blocks[r]={gate,done}};
      window.release=r=>{blocks[r].done();delete blocks[r]};
      window.limited=true;
      window.fetch=async(path,opt={})=>{
        const route=path.split('?')[0];
        ops.push(route);
        const block=blocks[route];if(block)await block.gate;
        if(limited&&route==='/review/threads/case06/prepare-reply')
          return new Response(JSON.stringify({detail:'Gmail 暂时限流'}),{status:429,headers:{'Retry-After':'60'}});
        if(route==='/review/threads/case07/prepare-reply')
          return new Response(JSON.stringify({status:'preparing',thread:fixture.inbox[6].thread,verification_required:true,
            verification_retry_after:window.serverCooldown||0,
            provisional:{message_id:'message07',draft_id:'old-07',source:'generated',body:'Saved snapshot'}}));
        if(route==='/review/threads/case07/verified-draft'&&window.cloudRecovered){
          const entry=fixture.inbox[6];
          return new Response(JSON.stringify({status:'ready',draft:{...entry.thread,id:'old-07',
            revision:'new-cloud-revision',stale:false,to:entry.email,body:'Changed in Gmail',composer_saved:true}}));
        }
        if(route==='/review/threads/case07/verified-draft')
          return new Response(JSON.stringify({detail:'Gmail 暂时限流'}),{status:429,headers:{'Retry-After':'60'}});
        const result=await base(path,opt);
        if(!route.endsWith('/customer-profile')||!route.includes('case05')&&!route.includes('case06'))return result;
        const data=await result.json(),mid=data.inquiry.latest_message_id;
        return new Response(JSON.stringify({...data,image_evidence:{version:1,images:[
          {message_id:mid,index:0,status:'read',methods:['ocr'],facts:[]}],facts:[]}}));
      };
      for(const n of [5,6]){
        const v=fixture.inbox[n-1],mid=v.thread.latest_customer_message_id;
        if(n===5)v.body='Previously saved';
        v.thread.turns[0].attachments=[{filename:'label.png',mime_type:'image/png'}];
        v.readings=[{index:0,message_id:mid,filename:'label.png',status:'pending'}];
        v.inquiry={latest_message_id:mid,models:['Break X1'],resolution_status:'resolved'};
        v.profile={summary_scope:'current_inquiry',product_summary:{},product_summary_sources:{}};
        if(n===6){
          v.profile.product_summary.serial_number='BKX1a26010100088';
          v.profile.product_summary_sources.serial_number={method:'attachment_ocr',reading_status:'read',
             reading_reliability:'high_confidence_ocr',message_id:mid,index:0,thread_id:v.thread.thread_id};
        }
      }
    }""")
    def count(path):
        return js("path=>ops.filter(r=>r===path).length",path)
    def click(n):
        loc(f'[data-id=case{n:02}]').click()
    def ready(n):
        wait("n=>selected?.thread_id===n&&!selected.fromList&&$('customer-profile-panel').getAttribute('aria-busy')==='false'",arg=f'case{n:02}')
    a='/review/threads/case02'
    prep=a+'/prepare-reply'
    js("a=>{hold(a+'/prepare-reply');hold(a)}",a)
    click(2);click(2);click(2)
    click(3);ready(3);click(2)
    assert count(a)==count(prep)==1
    js("a=>{release(a+'/prepare-reply');release(a)}",a)
    ready(2)
    assert loc('#editor').input_value().startswith('Hi,')
    print('PASS repeated click and switch away/back share one original and one preparation')
    retry=a+'/retry-attachments'
    js('hold',retry)
    loc('.file-retry').click()
    click(3);ready(3);click(2);ready(2)
    if not loc('.file-retry').is_disabled():loc('.file-retry').click()
    assert count(retry)==1
    js('release',retry)
    wait("!document.querySelector('.file-retry')")
    before=count(prep)
    js("$('refresh').onclick()")
    assert count(prep)==before and count(retry)==1
    print('PASS re-enter during re-read shares one request, refresh of unchanged row does not regenerate')
    click(5);ready(5)
    profile='/review/threads/case05/customer-profile'
    assert '已读取' in loc('.inbound-reading').inner_text()
    for _ in range(3):page.clock.fast_forward(6500)
    assert count(profile)==1
    loc('.inbound-file [data-file]').click()
    wait("$('attachment-image').naturalWidth===1")
    loc('#attachment-close').click()
    page.clock.fast_forward(300)
    assert binary==[photo] and count(photo+'/preview')==1 and count(profile)<=2
    print('PASS finished OCR stops obsolete draft polling. One preview metadata GET, one image GET')
    b='/review/threads/case06'
    js('hold',b)
    click(6)
    wait("$('save-state').innerText.includes('限流')")
    click(6)
    assert count(b)==count(b+'/prepare-reply')==1
    editor=loc('#editor')
    editor.fill('My unsaved reply.')
    manual=editor.input_value()
    assert manual.startswith('My unsaved reply.')
    js('release',b)
    ready(6)
    assert loc('.serial-field dd').inner_text()=='BKX1a26010100088'
    assert editor.input_value()==manual and not js('!!selected.revision')
    page.screenshot(path=out/'verified-local-ocr.png')
    page.clock.fast_forward(61000)
    assert count(b+'/prepare-reply')==1
    assert editor.input_value()==manual
    editor.fill('')
    js('window.limited=false')
    # Clearing an already synced reply is an edit. Clicking its selected row
    # must keep the editor intact. Reopen the conversation from another row.
    click(6)
    assert editor.input_value()=='' and count(b+'/prepare-reply')==1
    click(5);ready(5);click(6)
    wait("ops.filter(p=>p.endsWith('case06/prepare-reply')).length===2")
    click(7)
    loc('#verify-draft').click()
    wait('selected.verificationError===true&&!selected.verificationBusy')
    checks=count('/review/threads/case07/verified-draft')
    assert checks==1,checks
    assert loc('#send').is_disabled() and editor.input_value()=='Saved snapshot' and not editor.is_editable()
    assert '限流' in loc('#save-state').inner_text()
    page.clock.fast_forward(61000)
    assert count('/review/threads/case07/verified-draft')==1
    assert '可重新核验' in loc('#save-state').inner_text() and loc('#send').is_disabled()
    loc('#verify-draft').click()
    wait("ops.filter(p=>p.endsWith('case07/verified-draft')).length===2")
    print('PASS cloud verification stays read-only during cooldown and accepts an explicit retry after expiry')
    click(5);ready(5)
    js("window.serverCooldown=120;hold('/review/threads/case07/prepare-reply')")
    click(7)
    assert editor.input_value()=='Saved snapshot'
    editor.fill('My change before verification')
    js("release('/review/threads/case07/prepare-reply')")
    wait('selected.verificationError&&!selected.verificationBusy')
    for _ in range(3):loc('#verify-draft').click()
    assert count('/review/threads/case07/verified-draft')==2
    assert editor.input_value()=='My change before verification' and loc('#send').is_disabled()
    js('window.cloudRecovered=true')
    page.clock.fast_forward(121000)
    loc('#verify-draft').click()
    loc('#compare-existing').wait_for()
    assert editor.input_value()=='My change before verification'
    assert js('savedAlternative.body')=='Changed in Gmail'
    assert count('/review/threads/case07/verified-draft')==3
    print('PASS reopen paints bound snapshot before prepare returns; zero verifies during server cooldown; one recovery compares the latest draft and keeps manual text')
    assert not js("ops.some(p=>p.endsWith('/send')||p.includes('/rewrite')||p.endsWith('/sync-retry'))")
    assert not errors,errors
    print('PASS 429 and delayed original still show verified OCR without changing text. No automatic retry, explicit reopen works after expiry')
