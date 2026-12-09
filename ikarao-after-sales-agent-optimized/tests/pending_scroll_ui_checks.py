"""Wheel through a paged synthetic inbox under the workbench's production CSP. No network."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from browser_fixture import synthetic_page

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True)
out = Path(parser.parse_args().output).resolve()
out.mkdir(parents=True, exist_ok=True)
nonce = 'c3ludGhldGlj'
html = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text()).replace('__NONCE__',nonce)
csp = ("default-src 'none'; script-src 'nonce-"+nonce+"'; style-src 'nonce-"+nonce+
       "'; connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
rows = [dict(id=f'case{i:03}',thread_id=f'case{i:03}',latest_customer_message_id=f'm{i}',
             subject=f'Synthetic request {i}',customer=f'case{i:03}@example.test',
             reply_state='pending',has_agent_draft=i<=115) for i in range(1,121)]
opened, queries, errors, checks = [], [], [], []
visible_batches = []

def intercept(route):
    req=route.request
    u=urlsplit(req.url)
    path=u.path
    if u.netloc!='fixture.test':
        return route.abort()
    if path=='/workbench':
        return route.fulfill(content_type='text/html',headers={'Content-Security-Policy':csp},body=html)
    if path=='/review/mailbox/visible' and req.method=='POST':
        ids=req.post_data_json['thread_ids']
        visible_batches.append(ids)
        return route.fulfill(json={'items':[r for r in rows if r['id'] in ids], 'missing':[]})
    if req.method=='PUT' and path.endswith('/presence'):
        return route.fulfill(json={'busy':False})
    if path.endswith('/staged-uploads') and req.method=='GET':
        return route.fulfill(json={'items':[]})
    if req.method!='GET' and not (req.method=='POST' and path.endswith('/prepare-reply')):
        errors.append('unexpected write '+path)
        return route.abort()
    if path=='/review/mailboxes':return route.fulfill(json=dict(mailboxes=[dict(id='default',email='staff@example.test',enabled=True,available=True,revision=0,status='connected')],admin=False,selected_id='default',oauth_configured=False))
    if path=='/review/channels':return route.fulfill(json={'channels':[]})
    if path=='/review/settings':return route.fulfill(json={'personal':{'signature':'','revision':1}})
    if path=='/review/status':
        result=dict(mailbox='staff@example.test',user=dict(id='demo',role='staff',name='Demo'),send_enabled=False)
    elif path=='/review/mailbox':
        q={k:v[0] for k,v in parse_qs(u.query).items()}
        queries.append(q)
        start=100 if q.get('page_token')=='900:case100' else 0
        ordered=rows[::-1] if q.get('sort') in ('oldest','waiting') else rows
        result=dict(threads=ordered[start:start+100],total=len(rows),next_page_token='' if start else '900:case100',
                    sync=dict(phase='incremental',older_archive='in_progress'))
    elif path.startswith('/review/threads/') and 'message_id' in parse_qs(u.query):
        tid=path.split('/')[3]
        r=next(row for row in rows if row['id']==tid)
        mid=r['latest_customer_message_id']
        assert parse_qs(u.query)['message_id']==[mid]
        turn=dict(id=mid,sender=r['customer'],body=r['subject'])
        result=dict(**r,mailbox_id='default',selected_message_id=mid,selected_message=turn,turns=[turn])
    elif path.endswith('/prepare-reply'):
        tid=path.split('/')[3]
        opened.append(tid)
        r=next(r for r in rows if r['id']==tid)
        result=dict(status='ready',draft={**r,'id':'d-'+tid,'to':r['customer'],'revision':'r-'+tid,
                    'body':'Synthetic reply for '+tid,'turns':[dict(id=r['latest_customer_message_id'],sender=r['customer'],body=r['subject'])]})
    elif path.endswith('/customer-profile'):
        result=dict(email=path.split('/')[3]+'@example.test',profile=dict(fields={},revision=1,purchases=[]),inquiry=dict(models=[]))
    elif path.endswith('/composer'):
        result=dict(uploads=[],tracking=False)
    elif path=='/review/automation':
        result=dict(enabled=False,ready=True)
    elif path.startswith('/review/mailbox/export-count'):
        result=dict(status='ready',threads=120,messages=120)
    else:
        errors.append('unexpected route '+path)
        return route.abort()
    route.fulfill(content_type='application/json',body=json.dumps(result))

with synthetic_page(out,viewport={'width':1440,'height':900}) as page:
    page.set_default_timeout(5000)
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.route('**/*',intercept)
    page.add_init_script("""window.styleViolations=[];document.addEventListener('securitypolicyviolation',e=>{
      if(e.violatedDirective==='style-src-attr')styleViolations.push(e.violatedDirective)
    })""")
    # Playwright wait_for_function retries with eval, disallowed by the production CSP.
    def until(predicate,arg=None):
        for _ in range(100):
            if page.evaluate(predicate,arg):
                return
            page.wait_for_timeout(50)
        raise AssertionError((predicate,arg,opened,errors))
    page.goto('http://fixture.test/workbench')
    until("selected?.id==='d-case001' && rows.length===100")
    box=page.locator('#draft-list')
    def snapshot():
        return box.evaluate("""e=>{
          const bounds=e.getBoundingClientRect(),items=[...e.querySelectorAll('.draft')];
          const visible=items.filter(b=>{const r=b.getBoundingClientRect();return r.top>=bounds.top-1 && r.bottom<=bounds.bottom+1});
          return {loaded:rows.length,nodes:items.length,top:e.scrollTop,height:e.scrollHeight,
            visible:visible.map(b=>b.dataset.id),selected:selected?.thread_id,violations:styleViolations.length};
        }""")
    def note(label):
        s=snapshot()
        print(label,s,flush=True)
        checks.append(dict(step=label,**s))
        return s
    def wheel_to(index,click=True):
        tid=f'case{index:03}'
        bounds=box.bounding_box()
        page.mouse.move(bounds['x']+bounds['width']/2,bounds['y']+bounds['height']/2)
        stalled=0
        for _ in range(65):
            state=snapshot()
            if tid in state['visible']:
                break
            page.mouse.wheel(0,345)
            page.wait_for_timeout(70)
            stalled=stalled+1 if snapshot()['top']==state['top'] else 0
            if stalled>3:
                break
        state=note('wheel '+tid)
        assert tid in state['visible'],state
        if click:
            # Physical click only after the wheel has brought this row fully into view.
            b=page.locator('[data-id="'+tid+'"]').bounding_box()
            page.mouse.click(b['x']+b['width']/2,b['y']+b['height']/2)
            until("tid=>selected?.id==='d-'+tid",arg=tid)
            assert page.locator('#editor').input_value()=='Synthetic reply for '+tid
            assert abs(snapshot()['top']-state['top'])<2
    def background():
        before=snapshot()
        page.evaluate('refreshBackground()')
        after=note('background refresh')
        for key in ('top','loaded','visible','selected'):
            assert after[key]==before[key],(before,after)
    first=note('first page')
    assert page.locator('#load-more').is_visible()
    wheel_to(21);background()
    wheel_to(64);wheel_to(100);wheel_to(101);wheel_to(120);background()
    assert first['nodes']==100 and snapshot()['nodes']==120 and not page.locator('#load-more').is_visible()
    assert opened==['case001','case021','case064','case100','case101','case120'],opened
    assert sum(bool(q.get('page_token')) for q in queries)==1
    page.screenshot(path=out/'last-pending.png')
    for edited in (False, True):
        if edited:
            page.locator('#editor').fill('Unsaved changes to case120')
        before=snapshot()
        text=page.locator('#editor').input_value()
        count=len(queries)
        page.locator('#refresh').click()
        until("!paging && rows.length===120")
        after=note('manual refresh with edits' if edited else 'manual refresh')
        assert len(queries)>=count+2 and queries[-1].get('page_token')=='900:case100'
        assert page.locator('#editor').input_value()==text
        for key in ('top','loaded','visible','selected'):
            assert after[key]==before[key],(before,after)
        assert opened[-1]=='case120' and len(opened)==6,opened
    # The selected row may be far outside the visible page. Both must refresh.
    box.evaluate('e=>e.scrollTop=5500')
    page.wait_for_timeout(100)
    rows[119].update(reply_state='replied',draft_id='supplement',has_supplement_draft=True)
    before_requests=len(queries)
    background()
    assert len(queries)==before_requests and 'case120' in visible_batches[-1]
    assert len(visible_batches[-1])<=12 and set(snapshot()['visible'])<=set(visible_batches[-1])
    assert page.locator('[data-id=case120] .tag').inner_text()=='已回复 · 补充草稿'
    assert page.locator('#editor').input_value()=='Unsaved changes to case120'
    assert page.evaluate('selected.stale') and page.locator('#save').is_disabled()
    assert opened[-1]=='case120' and len(opened)==6
    print('PASS bounded sync updates visible rows and offscreen selected draft without overwriting edits')
    rows[119].update(reply_state='pending',draft_id='',has_supplement_draft=False)
    page.on('dialog',lambda dialog:dialog.accept())
    page.reload()
    until("selected?.id==='d-case001' && rows.length===100 && !paging")
    page.locator('#load-more').click()
    until("rows.length===120 && !paging")
    assert note('manual refresh and load more')['nodes']==120
    assert all(q.get('scope')=='recent' and q.get('draft_filter')=='all' for q in queries)
    for sort in ('oldest','newest'):
        page.locator('#mail-sort').click()
        until("rows.length===100 && !paging")
        page.locator('#load-more').click()
        until("rows.length===120 && !paging")
        assert [q.get('sort') for q in queries[-2:]]==[sort,sort]
        assert queries[-1].get('page_token')=='900:case100'
        ids=page.evaluate("rows.map(r=>r.id)")
        assert ids==[row['id'] for row in (rows if sort=='newest' else rows[::-1])]
    print('PASS both time directions retain server order and cursor over both pages')
    page.evaluate("changeTab('archive')")
    until("rows.length===120 && !next")
    assert snapshot()['nodes']<60
    wheel_to(120,click=False)
    assert snapshot()['violations']==0
    assert not errors,errors
    (out/'wheel-results.json').write_text(json.dumps(dict(checks=checks,opened=opened,errors=errors),indent=2))
    print('PASS pending wheel, clicks, pagination, background and manual refresh, virtualized history')
