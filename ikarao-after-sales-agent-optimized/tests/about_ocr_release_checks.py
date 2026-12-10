"""Chrome release check fed by the profile API's actual synthetic MPO replay.

Without --profile-json, run the native OCR case in-process. CI can instead use
the JSON produced by that case on the Linux release image. No email is sent.
"""
import argparse
import asyncio
import json
from pathlib import Path

from test_about_ocr_release import AboutScreenRelease, FILE, MESSAGE, SERIAL, THREAD

parser = argparse.ArgumentParser()
parser.add_argument('--output', type=Path)
parser.add_argument('--export-profile', type=Path)
parser.add_argument('--profile-json', type=Path)
args = parser.parse_args()
if not args.output and not args.export_profile:
    parser.error('Supply --output or --export-profile')
if args.profile_json and args.export_profile:
    parser.error('Export requires a fresh native replay')
if args.profile_json:
    response = json.loads(args.profile_json.read_text())
else:
    case = AboutScreenRelease()
    case.setUp()
    try:
        _, response = asyncio.run(case.replay())
    finally:
        case.tearDown()
        case.doCleanups()
assert response['profile']['product_summary']['serial_number'] == SERIAL
assert response['profile']['product_summary_sources']['serial_number']['message_id'] == MESSAGE
if args.export_profile:
    args.export_profile.write_text(json.dumps(response, ensure_ascii=False))
if not args.output:
    raise SystemExit(0)
from browser_fixture import synthetic_page
args.output.mkdir(exist_ok=True, parents=True)
root = Path(__file__).resolve().parents[1]
scripts = '\n'.join((root/'tests'/name).read_text() for name in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
html = (root/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
html = html.replace('<script nonce="__NONCE__">','<script>'+scripts.replace('</script>',r'<\/script>')+'</script><script>',1)
html = html.replace('\ninit();','\nbootFastInbox();')
with synthetic_page(args.output, viewport={'width':1440,'height':900}) as page:
    page.route('**/*', lambda req: req.fulfill(body=html, content_type='text/html')
               if req.request.url=='https://fixture.test/workbench' else req.abort())
    page.goto('https://fixture.test/workbench')
    page.wait_for_function("selected?.thread_id==='case01' && !selected.fromList")
    page.evaluate("""({response, tid, filename}) => {
      const item=fixture.inbox.find(v=>v.thread.thread_id===tid);
      item.thread.turns[0].attachments=[{filename,mime_type:'image/jpeg'}];
      const base=window.fetch;
      const hold=new Promise(resolve=>{window.finishProfile=resolve});
      window.fetch=async (path,opts)=>{
        if(new URL(path, location).pathname==='/review/threads/'+tid+'/customer-profile'){
          await hold;
          return {ok:true,status:200,json:async()=>response};
        }
        return base(path,opts);
      };
    }""", {'response':response, 'tid':THREAD, 'filename':FILE})
    page.locator('[data-id=case02]').first.click()
    editor = page.locator('#editor')
    editor.fill('Synthetic unsaved reply.')
    page.evaluate('window.finishProfile()')
    profile = page.locator('#customer-profile-view')
    page.wait_for_function("serial=>document.getElementById('customer-profile-view').innerText.includes(serial)", arg=SERIAL)
    assert 'Break X2' in page.locator('#consultation-models').inner_text()
    assert editor.input_value()=='Synthetic unsaved reply.'
    assert profile.locator('dd').first.inner_text()==SERIAL
    page.screenshot(path=str(args.output/'synthetic-about.png'))
    print('PASS real image-derived SN and model visible after delayed profile response; unsaved draft retained')
