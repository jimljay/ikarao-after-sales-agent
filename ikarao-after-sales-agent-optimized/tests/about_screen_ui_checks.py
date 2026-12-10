"""Synthetic About-screen pixels and production field projection through the workbench."""
import argparse
import asyncio
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageFont

from browser_fixture import synthetic_page
from app.document_reading import read_document
from app.image_evidence import aggregate, local
from app.inquiry_resolution import resolve
from app.customer_inquiry import product_summary
from app.workbench_features import FeatureStore

ROOT = Path(__file__).resolve().parents[1]
SERIAL = 'BKX2b25120100678'


def about_image():
    image = Image.new('RGB', (1250, 560), 'white')
    draw = ImageDraw.Draw(image)
    font_path = Path('/System/Library/Fonts/Supplemental/Arial.ttf')
    if not font_path.exists():
        font_path = 'DejaVuSans.ttf'
    font = ImageFont.truetype(str(font_path), 42)
    draw.text((60, 36), 'About device', font=font, fill='black')
    for i, (label, value) in enumerate([('Model', 'Ikarao X2'), ('Serial Number', SERIAL), ('Firmware version', 'V2.4.8')]):
        y = 160 + 100 * i
        draw.text((60, y), label, font=font, fill='black')
        draw.text((550, y), value, font=font, fill='black')
    file = io.BytesIO()
    image.save(file, format='PNG')
    return file.getvalue()


def profile_from_image(out):
    data = about_image()
    (out/'synthetic-about.png').write_bytes(data)
    reading = local(dict(read_document(data, 'About.png', 'image/png'), message_id='message02',
                         index=0, filename='About.png', mime_type='image/png'))
    email = 'case02@example.test'
    turn = dict(id='message02', role='customer', sender=email, body='Here is my screen.',
                attachments=[dict(filename='About.png', mime_type='image/png')])
    view = dict(thread_id='case02', turns=[turn], attachment_readings=[reading])
    settings = SimpleNamespace(llm_api_key='', llm_model='mock', llm_provider='mock')
    with tempfile.TemporaryDirectory() as tmp:
        store = FeatureStore(Path(tmp)/'profile.db', 'support@example.test')
        inquiry = asyncio.run(resolve(store, view, email, settings))
        fields, ambiguous, sources = product_summary(view, email, inquiry, {}, store.mailbox, True)
    assert inquiry['models'] == ['Break X2'] and fields['serial_number'] == SERIAL, (inquiry['models'], fields)
    return dict(email=email, inquiry=inquiry, image_evidence=aggregate([reading]), candidates=[],
                profile=dict(summary_scope='current_inquiry', revision=1, fields={}, purchases=[],
                             product_summary=fields, ambiguous_fields=ambiguous, product_summary_sources=sources))


def run(out):
    profile = profile_from_image(out)
    html = (ROOT/'app/static/workbench.html').read_text().replace(
        '/*__FEATURES__*/', (ROOT/'app/static/workbench_features.js').read_text())
    fixtures = '\n'.join((ROOT/'tests'/f).read_text() for f in ('workbench_ui_fixture.js', 'fast_reply_ui_fixture.js'))
    html = html.replace('<script nonce="__NONCE__">', '<script>'+fixtures.replace('</script>',r'<\/script>')+'</script><script>', 1)
    html = html.replace('\ninit();', '\nbootFastInbox();')
    with synthetic_page(out, viewport={'width':1440,'height':900}) as page:
        errors = []
        page.on('pageerror', lambda err: errors.append(str(err)))
        page.route('**/*', lambda r: r.fulfill(content_type='text/html', body=html)
                   if r.request.url=='https://fixture.test/workbench' else r.abort())
        page.clock.install()
        page.goto('https://fixture.test/workbench')
        page.wait_for_function("selected?.thread_id==='case01'&&!selected.fromList")
        page.evaluate("""good=>{
          const record=fixture.inbox[1], original=window.fetch;
          const file={filename:'About.png',mime_type:'image/png'};
          const failure={...file,index:0,message_id:'message02',status:'retryable_error',retryable:true,error:'识别超时，可以重试。'};
          record.thread.turns[0].attachments=[file];record.readings=[failure];
          const old=structuredClone(good);old.profile.product_summary={};old.inquiry.models=[];
          old.inquiry.sn_reading_pending=true;old.inquiry.resolution_status='pending';
          old.image_evidence={version:1,images:[{...failure,status:'failed',limitations:failure.error}]};
          window.fetch=async(url,options)=>{
            if(!url.endsWith('case02/customer-profile'))return original(url,options);
            if(fixture.reloadError)return new Response(JSON.stringify({detail:'Service unavailable'}),{status:503});
            return new Response(JSON.stringify(fixture.finished?good:old));
          };
        }""",profile)
        page.locator('[data-id="case02"]').click()
        page.wait_for_function("document.querySelector('#inquiry-pending').textContent.includes('超时')")
        badge=page.locator('#thread-messages .inbound-reading').first
        assert '超时' in badge.inner_text() and badge.locator('button').is_visible()
        for _ in range(10):
            page.clock.fast_forward(6100)
            if '超时' in page.locator('#customer-error').inner_text():
                break
        assert '超时' in page.locator('#customer-error').inner_text()
        assert '仍在读取' not in page.locator('#customer-profile-panel').inner_text()
        page.locator('#editor').fill('My unsaved reply stays exactly here.')
        page.locator('#customer-edit').click()
        page.locator('#customer-phone').fill('Manual unsaved phone')
        page.evaluate('fixture.reloadError=true')
        page.locator('#customer-retry').click()
        page.wait_for_function("document.querySelector('#customer-error').textContent.includes('重新载入失败')")
        assert page.locator('#customer-phone').input_value()=='Manual unsaved phone'
        page.evaluate('fixture.reloadError=false;fixture.finished=true')
        page.locator('#customer-retry').click()
        page.wait_for_function("document.querySelector('#customer-error').textContent.includes('当前编辑保留')")
        assert page.locator('#customer-phone').input_value()=='Manual unsaved phone'
        page.locator('#customer-edit-cancel').click()
        page.wait_for_function("document.querySelector('#customer-profile-view').innerText.includes('"+SERIAL+"')")
        assert page.locator('#consultation-models').inner_text()=='Break X2'
        assert page.locator('#customer-profile-view dd').first.inner_text()==SERIAL
        expected_label={'read':'已读取','partial':'部分读取'}[profile['image_evidence']['images'][0]['status']]
        assert expected_label in badge.inner_text() and badge.locator('button').count()==0, badge.inner_text()
        assert page.locator('#editor').input_value()=='My unsaved reply stays exactly here.'
        assert not page.locator('#inquiry-pending').is_visible()
        assert not errors, errors
        page.screenshot(path=out/'about-fields.png')
        print('PASS synthetic pixels to native OCR, inquiry and five-field UI; timeout, failed reload, deferred manual edit, saved attachment snapshot and unsaved reply')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',required=True,type=Path)
    output=parser.parse_args().output.resolve()
    output.mkdir(parents=True,exist_ok=True)
    run(output)
