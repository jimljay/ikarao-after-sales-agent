"""Ordinary media and limited attachment UI, using two generated local media fixtures."""
import argparse
import asyncio
import time
import base64
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.responses import Response
from playwright.sync_api import expect
from browser_fixture import synthetic_page
from test_meta_messaging import MetaConnection
from app import social_inbox as inbox, social_reading

root=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser()
parser.add_argument('--output',required=True,type=Path)
out=parser.parse_args().output.resolve()
out.mkdir(exist_ok=True,parents=True)
html=(root/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
shim=(root/'tests/workbench_ui_fixture.js').read_text().replace('</script',r'<\/script')
html=html.replace('<script nonce="__NONCE__">','<script>const wire=window.fetch.bind(window);'+shim+'</script><script>',1)
html=html.replace('\ninit();',"""\nfixtureBoot();
const simulated=window.fetch;
window.fetch=(path,opt)=>String(path).startsWith('/review/social/')?wire(path,opt):simulated(path,opt);
""")
with ExitStack() as stack:
    fixture=MetaConnection()
    fixture.setUp()
    stack.callback(fixture.doCleanups)
    fixture.user.update(id='demo-user',role='staff')
    for index,kind in enumerate(('image','video','ephemeral')):
        inbox.save_message(fixture.db,dict(channel='instagram',asset_id='ig1',peer_id='peer',message_id=kind,
                                           direction='inbound',timestamp_ms=1000+index,attachment_types=[kind]))
    inbox.save_message(fixture.db,dict(channel='instagram',asset_id='ig1',peer_id='peer',message_id='text',
                                      direction='inbound',timestamp_ms=1100,text='Where is the tracking number?'))
    key=social_reading.reading_key('instagram','ig1')
    fixture.db._atomic(key,lambda _: ({'kind':'social-reading-source','status':'verified','epoch':'fixture',
                                      'valid_until':time.time()+600},None))
    asyncio.run(social_reading.prepare(fixture.db,'instagram','ig1',None))
    def attachments(thread,row,unique,refresh=False):
        assert row['id'] in ('image','video')
        return {'a'*64:(row['id'],'content','thumb')}
    stack.enter_context(patch.object(inbox.instagram_media,'attachments',side_effect=attachments))
    page=stack.enter_context(synthetic_page(out,viewport={'width':1440,'height':900}))
    calls=[]
    def route(r):
        path=urlsplit(r.request.url)
        assert path.hostname=='synthetic.invalid'
        if path.path=='/workbench':
            return r.fulfill(body=html,content_type='text/html')
        assert r.request.method=='GET' and path.path.startswith('/review/social/')
        calls.append(path.path)
        res=fixture.client.get(path.path+'?'+path.query,headers={'x-workbench-actor':'demo-user'})
        return r.fulfill(status=res.status_code,body=res.content,content_type=res.headers['content-type'])
    page.route('**/*',route)
    page.goto('http://synthetic.invalid/workbench')
    sample=page.evaluate("""async()=>{
      const canvas=document.createElement('canvas');canvas.width=32;canvas.height=32;
      const ctx=canvas.getContext('2d'),stream=canvas.captureStream(10),rec=new MediaRecorder(stream,{mimeType:'video/webm'});
      const parts=[];rec.ondataavailable=e=>parts.push(e.data);
      const video=new Promise(resolve=>rec.onstop=()=>{
        const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.readAsDataURL(new Blob(parts));
      });rec.start();for(let i=0;i<4;i++){ctx.fillStyle=i%2?'#123':'#abc';ctx.fillRect(0,0,32,32);await new Promise(r=>setTimeout(r,100));}
      rec.stop();stream.getTracks().forEach(t=>t.stop());return [canvas.toDataURL(),await video];
    }""")
    image,video=[base64.b64decode(s.split(',')[1]) for s in sample]
    def serve(url,kind,range_header,user_agent):
        return Response(image if kind=='image' else video,media_type='image/png' if kind=='image' else 'video/webm')
    stack.enter_context(patch.object(inbox.instagram_media,'serve',side_effect=serve))
    page.locator('#instagram-entry').click()
    page.locator('[data-tab="instagram-history"]').click()
    expect(page.get_by_text('限时内容，请前往 Instagram 手机端查看')).to_be_visible()
    link=page.get_by_role('link',name='打开 Instagram 收件箱')
    expect(link).to_have_attribute('href','https://www.instagram.com/direct/inbox/')
    assert not any('/media/' in path for path in calls)
    before_summary=len(calls)
    page.get_by_text('中文来意与摘要',exact=True).click()
    expect(page.get_by_text('近期来信涉及物流。',exact=True)).to_be_visible()
    assert len(calls)==before_summary
    page.locator('.social-row').first.click()
    expect(page.get_by_text('限时内容，请前往 Instagram 手机端查看')).to_be_visible()
    assert not any('/media/' in path for path in calls)
    preview_buttons=page.get_by_role('button',name='预览附件')
    expect(preview_buttons).to_have_count(2)
    for remaining in (1, 0):
        preview_buttons.first.click()
        expect(preview_buttons).to_have_count(remaining)
    expect(page.locator('.ig-media-open img')).to_have_count(1)
    expect(page.locator('.ig-media-open video')).to_have_count(1)
    page.wait_for_function("document.querySelector('.ig-media-open video')?.videoWidth===32")
    page.wait_for_function("Array.from(document.querySelectorAll('.ig-media-open img')).every(i=>i.naturalWidth>0)")
    page.get_by_role('button',name='查看大图').click()
    page.wait_for_function("document.querySelector('#ig-media-body img')?.naturalWidth===32")
    page.locator('#ig-media-close').click()
    page.get_by_role('button',name='播放视频').click()
    page.wait_for_function("document.querySelector('#ig-media-body video')?.currentTime>0",timeout=5000)
    page.locator('#ig-media-close').click()
    assert not page.locator('#ig-media-body video').count()
    limited=inbox.digest(inbox.digest('instagram','ig1','peer'),'ephemeral')
    assert not any(limited in path for path in calls)
    print('PASS: reopen and summary expansion performed no external or media requests; image thumbnail and video first frame decoded; full image opened; video played; dialog cleaned up; limited item made zero media requests.')
