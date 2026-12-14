"""Offline Chrome checks for multi-image evidence. No external transport."""
import argparse
import sys
from pathlib import Path
from browser_fixture import synthetic_page

root = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from app.image_evidence import aggregate, local, snapshot, prompt_evidence
from app.customer_inquiry import product_summary

def actual_evidence():
    # Feed synthetic OCR into production aggregation and profile projection.
    texts=['Break X2\nSerial Number: BKX2d90123456\nFirmware version: 2.4.6\nError code: E-105',
           'Amazon Order # 111-2222222-3333333\nOrder date: 2026-10-21\nCustomer phone: +1 202 555 0147']
    rows=[local(dict(status='read',index=i,kind='image',message_id='message03',thread_id='case03',
                     filename=f'image-{i}.jpg',text=text,confidence=.99)) for i,text in enumerate(texts)]
    email='case03@example.test'
    view=dict(thread_id='case03',attachment_readings=rows,
              turns=[dict(id='message03',sender=email,body='My screen is dim. Please see my photos.')])
    inquiry=dict(models=['Break X2'],latest_message_id='message03',relevant_facts=[])
    summary,ambiguous,sources=product_summary(view,email,inquiry,{},'support@example.test',True)
    used=prompt_evidence(view,inquiry,summary)['visible_facts']
    draft=aggregate(snapshot(rows,used))
    assert draft['used_facts'] and all(f['field']!='phone' for f in draft['used_facts'])
    return dict(image_evidence=aggregate(rows),draft=draft,inquiry=inquiry,profile=dict(summary_scope='current_inquiry',
                product_summary=summary,ambiguous_fields=ambiguous,product_summary_sources=sources))

parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True)
out = Path(parser.parse_args().output).resolve()
out.mkdir(parents=True, exist_ok=True)
html = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text())
fixtures = '\n'.join((root/'tests'/f).read_text() for f in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js'])
html = html.replace('<script nonce="__NONCE__">','<script>'+fixtures.replace('</script>',r'<\/script>')+'</script><script>',1)
html = html.replace('\ninit();','\nbootFastInbox();')
errors=[]
with synthetic_page(out, viewport={'width':1440,'height':900}) as page:
    page.set_default_timeout(6000)
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.route('**/*',lambda r:r.fulfill(content_type='text/html',body=html)
               if r.request.url=='https://fixture.test/workbench' else r.abort())
    page.goto('https://fixture.test/workbench')
    js,wait,loc=page.evaluate,page.wait_for_function,page.locator
    wait("selected?.thread_id==='case01'&&!selected.fromList")
    js(r"""()=>{
      const base=window.fetch, v=fixture.inbox[1],mid='message02';
      const img=(index,kind,status='read')=>({index,kind,status,message_id:mid,filename:'demo-'+index+'.jpg',
        methods:index===0?['barcode','ocr']:['vision'],limitations:['private-token'],facts:[],candidates:[]});
      const fact=(index,field,value)=>({index,message_id:mid,field,value,method:index===0?'barcode':'vision'});
      const images=[img(0,'label'),img(1,'about'),img(2,'order','pending'),img(3,'fault','failed'),img(4,'error','partial')];
      v.thread.turns[0].attachments=images.map(i=>({filename:i.filename,mime_type:'image/jpeg'}));
      v.readings=images.map(i=>({...i,used_for_draft:i.index===0}));
      const facts=[fact(0,'serial_number','BKX2d90123456'),fact(1,'version','2.4.6'),fact(4,'error_code','E-105')];
      v.flags={image_evidence:{version:1,images:images.slice(0,2),facts:[facts[0],facts[1]],used_facts:[facts[0]],candidates:[],conflicts:[]}};
      v.inquiry={latest_message_id:mid,models:['Break X2']};
      fixture.ev={version:1,images,facts,candidates:[fact(1,'symptom','偶发断音')],conflicts:[]};
      const source={method:'attachment_ocr',thread_id:'case02',message_id:mid,reading_status:'read',reading_reliability:'high_confidence_ocr'};
      v.profile={summary_scope:'current_inquiry',product_summary:{serial_number:facts[0].value},
        product_summary_sources:{serial_number:source}};
      fixture.complete=()=>{
        images[2].status='read';
        const values={channel:'Online store',order_number:'TEST-8124',phone:'+1 202 555 0147'};
        Object.assign(v.profile.product_summary,values);
        for(const [field,value] of Object.entries(values)){
          v.profile.product_summary_sources[field]={...source,attachment:'demo-2.jpg'};
          facts.push(fact(2,field,value));
        }
        facts.push(fact(2,'purchase_date','2026-10-21'),fact(2,'bank_account','private-token'),
          fact(2,'symptom','4111 1111 1111 1111'),fact(3,'symptom','failed-token'),
          fact(2,'appearance','<img src=x onerror=alert(1)>'),{...fact(1,'version','foreign-token'),message_id:'foreign'});
        fixture.ev.conflicts=[fact(1,'price','USD 20'),fact(2,'price','USD 30')];
      };
      fixture.profileReads=0;
      window.fetch=async(url,opt={})=>{
        if(!url.endsWith('case02/customer-profile'))return base(url,opt);
        fixture.profileReads++;
        const value=await (await base(url,opt)).json();
        if(fixture.holdImage)await new Promise(resolve=>fixture.releaseImage=resolve);
        return new Response(JSON.stringify({...value,image_evidence:fixture.ev}));
      };
    }""")
    loc('[data-id="case02"]').click()
    wait("$('image-evidence').textContent.includes('读取中')")
    loc('#editor').fill('Handwritten reply stays here')
    js('fixture.complete()')
    wait("$('customer-profile-view').textContent.includes('TEST-8124')")
    assert js("fixture.profileReads===2")
    assert [loc("#consultation-models").text_content(),*loc("#customer-profile-view dd").all_text_contents()]==['Break X2','BKX2d90123456','Online store','TEST-8124','+1 202 555 0147','—']
    assert loc('#editor').input_value()=='Handwritten reply stays here'
    page.screenshot(path=out/'five-fields.png')
    print('PASS Late order and phone refresh at identical revision even with SN present, preserving unsaved text')
    loc('#show-details').click()
    panel=loc('#image-evidence')
    text=panel.inner_text()
    for item in ['已供起草参考','2.4.6','E-105','已识别','待核对','偶发断音','冲突','2026-10-21','读取失败','部分读取']:
        assert item in text,(item,text)
    assert text.count('已供起草参考')==1
    for item in ['private-token','4111','alert','foreign-token','failed-token','202 555']:
        assert item not in text,(item,text)
    assert panel.locator('img').count()==0
    assert 'private-token' not in loc('#details-panel').text_content()
    assert 'undefined/' not in loc('#details-panel').text_content()
    page.screenshot(path=out/'details.png')
    print('PASS Matched draft snapshot only, facts, pending review, conflicts and failure separated; private and untrusted data excluded')
    loc('#close-details').click()
    loc('#customer-edit').click()
    loc('#customer-phone').fill('Manual value')
    js("""()=>{
      fixture.trigger=()=>{
        const readings=fixture.inbox[1].readings;
        readings[2].status='processing';
        updateIncomingReadings({...selected,attachment_readings:readings});
        readings[2].status='read';
        updateIncomingReadings({...selected,attachment_readings:readings});
      };
      const p=fixture.inbox[1].profile;
      p.product_summary.phone='Changed';
      p.ambiguous_fields=['channel','serial_number'];
      p.product_summary_sources.serial_number.method='manual';
      fixture.trigger();
    }""")
    wait("$('customer-error').textContent.includes('当前编辑保留')")
    assert loc('#customer-phone').input_value()=='Manual value'
    assert '当前编辑保留' in loc('#customer-error').inner_text()
    loc('#customer-edit-cancel').click()
    wait("$('customer-profile-view').textContent.includes('Changed')")
    assert loc("#customer-profile-view dd").all_text_contents()[:2]==["BKX2d90123456","—"]
    assert loc('#editor').input_value()=='Handwritten reply stays here'
    print('PASS Conflicting fields stay empty, saved manual SN wins and in-progress edits are deferred')
    js("fixture.holdImage=true;fixture.trigger()")
    wait("!!fixture.releaseImage")
    loc('[data-id="case20"]').click()
    wait("selected?.id==='d-case20'&&!$('customer-edit').classList.contains('hidden')")
    js("fixture.releaseImage()")
    page.wait_for_timeout(150)
    assert panel.text_content()=='' and 'BKX2' not in loc('#customer-profile-view').inner_text()
    assert loc('#editor').input_value()=='Previously saved reply for case20.'
    assert not js("fixture.calls.some(c=>c.path.endsWith('/send')||c.path.includes('/rewrite'))")
    assert not errors,errors
    print('PASS Late image response cannot cross threads or change the saved reply, no rewrite or send')
    js("""data=>{
        const base=window.fetch,v=fixture.inbox[2];
        v.body='Existing reply';v.flags={image_evidence:data.image_evidence};fixture.imageDraft=data.draft;
        v.profile=data.profile;v.inquiry=data.inquiry;
        v.thread.turns[0].attachments=data.image_evidence.images.map(i=>({filename:i.filename,mime_type:'image/jpeg'}));
        v.readings=data.image_evidence.images.map(i=>({...i,used_for_draft:false}));
        window.fetch=async(url,opt={})=>{
          const res=await base(url,opt);
          return url.endsWith('case03/customer-profile')?new Response(JSON.stringify({...await res.json(),image_evidence:data.image_evidence})):res;
        };
    }""",actual_evidence())
    loc('[data-id="case03"]').click()
    wait("$('customer-profile-view').textContent.includes('111-2222222-3333333')")
    assert loc('#customer-profile-view dd').all_text_contents()==['BKX2d90123456','Amazon','111-2222222-3333333','+1 202 555 0147','—']
    loc('#show-details').click()
    text=panel.inner_text()
    assert all(v in text for v in ('2.4.6','E-105','2026-10-21','仅本地识别')),text
    assert '已供起草参考' not in text
    js("selected.image_evidence=fixture.imageDraft;showQuality(selected)")
    assert panel.inner_text().count('已供起草参考')==js("fixture.imageDraft.used_facts.length")
    assert '已供起草参考' not in panel.locator('li').filter(has_text='电话').inner_text()
    page.set_viewport_size({'width':390,'height':840})
    assert panel.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    page.screenshot(path=out/'mobile.png')
    assert not errors,errors
    print('PASS Real local OCR projection and multi-image aggregation to Chrome, legacy draft, compact mobile details')
