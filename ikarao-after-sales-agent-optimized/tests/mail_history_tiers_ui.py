"""Offline workbench entry points with synthetic mailbox responses."""
import argparse
from pathlib import Path
from urllib.parse import urlparse,parse_qs
from browser_fixture import synthetic_page

parser=argparse.ArgumentParser()
parser.add_argument('--output',required=True,type=Path)
out=parser.parse_args().output
out.mkdir(parents=True,exist_ok=True)
root=Path(__file__).resolve().parents[1]/'app/static'
html=(root/'workbench.html').read_text().replace('/*__FEATURES__*/',(root/'workbench_features.js').read_text()).replace('__NONCE__','Y2hlY2s=')
url='https://fixture.test/workbench'
box={'id':'b','email':'box@example.test','revision':1,'available':True,'enabled':True}
user={'id':'op','name':'QA','role':'staff'}
turns=[{'id':'m1','sender':'qa@example.test','date':'older','body':'Case serial XYZ and the <example> literal.',
        'received_ms':1,'attachments':[{'filename':'device.png','mime_type':'image/png'}]},
       {'id':'m2','sender':'staff@example.test','date':'later','body':'Checked the device.','is_support':True,'received_ms':2}]
history={'mode':'long_archive','items':[{'message_id':'m1','date':'older','support':False,'quotes':[{'kind':'来信要点','text':'Case serial XYZ'}],'attachments':['device.png']}]}
view={'thread_id':'t','subject':'Audio issue','turns':turns,'history_view':history}
errors=[];calls=[]
with synthetic_page(out,viewport={'width':1380,'height':900}) as p:
    def route(r):
        u=urlparse(r.request.url);path=u.path
        if u.netloc!='fixture.test':errors.append('external');return r.abort()
        if path=='/workbench':return r.fulfill(content_type='text/html',body=html)
        if r.request.method!='GET':errors.append('unexpected write');return r.abort()
        if path=='/review/mailboxes':result={'mailboxes':[box],'selected_id':'b','admin':False}
        elif path in ('/review/profile','/review/status'):result={'user':user,'mailbox':box['email'],'send_enabled':False}
        elif path=='/review/settings':result={'personal':{'signature':'','revision':1},'company':{}}
        elif path=='/review/channels':result={'channels':[]}
        elif path=='/review/automation':result={'health':{'sync_enabled':True},'enabled':False,'ready':True}
        elif path in ('/review/mailbox','/review/mailboxes/unified'):result={'threads':[],'total':0,'sources':[box]}
        elif path.startswith('/review/history-text/'):
            assert r.request.headers.get('x-mailbox-id')=='b' and r.request.headers.get('x-workbench-actor')=='op'
            calls.append(path)
            if path.endswith('/search'):
                if 'after' in parse_qs(u.query):
                    result={'results':[{'thread':'t','message':'m1','version':'','subject':'Audio issue'}],'cursor':None}
                else:
                    result={'results':[],'cursor':{'after':'previous','retained':False,'version':''}}
            else:result={'view':view,'history':history,'raw_available':True}
        else:result={}
        return r.fulfill(json=result)
    p.route('**/*',route);p.on('pageerror',lambda e:errors.append(str(e)));p.goto(url)
    p.wait_for_function("status.user?.id==='op'")
    p.locator('[data-tab="archive"]').first.click()
    p.locator('#history-fulltext-open').click()
    p.locator('#history-text-query').fill('XYZ');p.locator('#history-text-form button').click()
    p.locator('#history-text-hits button').click()
    p.locator('#history-text-original pre').first.wait_for()
    assert p.locator('#history-text-original pre').first.text_content()==turns[0]['body']
    assert p.locator('#history-text-original a[download]').get_attribute('href').startswith('/review/history-text/source?')
    p.locator('#history-text-original summary').first.click()
    p.locator('#history-text-original').get_by_role('button',name='原信').click()
    assert p.locator('#history-text-original details[data-message-id=m1]').evaluate('n=>n.open')
    p.locator('#history-text-close').click()
    p.evaluate("v=>{selected=v;showThread(v)}",view)
    h=p.locator('#thread-messages > details')
    assert h.nth(0).evaluate('d=>d.open') and not h.nth(1).evaluate('d=>d.open')
    h.nth(0).get_by_role('button',name='原信').click()
    assert h.nth(1).evaluate('d=>d.open')
    assert p.locator('#thread-messages [data-file]').count()==1
    view['history_view']={**history,'mode':'with_summary'}
    p.evaluate("v=>showThread(v)",view)
    assert not h.nth(0).evaluate('d=>d.open') and h.nth(1).evaluate('d=>d.open')
    assert calls==['/review/history-text/search','/review/history-text/search','/review/history-text/original'] and not errors,(calls,errors)
    print('PASS archive search, original text, local source download link, per-message citation, attachments, age defaults, zero writes')
