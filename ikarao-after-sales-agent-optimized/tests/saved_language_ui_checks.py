"""Chrome against the inlined workbench, simulated Gmail and real language checks."""
import argparse
from pathlib import Path
from app.reply_quality import review_quality
from browser_fixture import synthetic_page, open_reply_options

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--output', required=True, type=Path)
out = parser.parse_args().output.resolve()
out.mkdir(parents=True, exist_ok=True)
fixtures = '\n'.join((root/'tests'/f).read_text() for f in ('workbench_ui_fixture.js', 'fast_reply_ui_fixture.js'))
html = (root/'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root/'app/static/workbench_features.js').read_text())
html = html.replace('<script nonce="__NONCE__">', '<script>'+fixtures.replace('</script>', r'<\/script>')+'</script><script>', 1)
html = html.replace('\ninit();', '\nbootFastInbox();')
turns = [dict(id='message04', subject='Cancellation Re: Order #DEMO1234 confirmed',
              sender='Alex <case04@example.test>', attachments=[], is_support=False,
              body='Hello, please cancel this order before it ships. Could you confirm whether this is still possible?\n\nOrder confirmation\nExample speaker')]
old = '您好 Alex，\n\n已收到您的取消订单请求。我们会先核对订单状态，再告知您是否仍能取消。\n\n此致，\nIkarao 团队'
new = 'Hi Alex,\n\nWe received your cancellation request. We will check the order status and let you know whether cancellation is still possible.'
def flags(text, lang='auto'):
    return dict(review_quality(dict(body=text,turns=turns), lang), editor_body=text, body=text)

errors = []
with synthetic_page(out,viewport=dict(width=1440,height=900),locale='zh-CN') as page:
    page.set_default_timeout(6500)
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.route('**/*',lambda r:r.fulfill(content_type='text/html',body=html)
               if r.request.url=='http://fixture.test/workbench' else r.abort())
    page.goto('http://fixture.test/workbench')
    js,wait,loc=page.evaluate,page.wait_for_function,page.locator
    wait("selected?.thread_id==='case01'&&!selected.fromList")
    js("""([turns,old,english])=>{
      window.oldView=old;window.english=english;
      const v=fixture.inbox[3];
      Object.assign(v.thread,{subject:turns[0].subject,turns});
      rows.find(row=>row.thread_id==='case04').subject=turns[0].subject;
      Object.assign(v,{flags:old,body:old.body,rewrite:english});
      const base=window.fetch;window.inputs=0;window.badRead=false;
      $('editor').addEventListener('input',()=>++inputs);
      window.fetch=async(path,opt={})=>{
        const res=await base(path,opt);
        if(path.includes('/d-case04/composer'))return new Response(JSON.stringify({uploads:[],tracking:true,staged_uploads:[]}));
        if(path.includes('case04/prepare-reply')){
          const data=await res.json();
          Object.assign(data.draft,{tracking_enabled:!!v.saved,composer_saved:!!v.saved,created_by_agent:false});
          return new Response(JSON.stringify(data));
        }
        if(opt.method==='PUT'&&path==='/review/drafts/d-case04'){
          const data=await res.json();
          v.saved=true;v.flags=badRead?old:english;v.body=v.flags.body;
          return new Response(JSON.stringify({...data,...v.flags,reply_body:v.body,tracking_enabled:true,composer_saved:true}));
        }
        return res;
      };
    }""",[turns,flags(old),flags(new)])
    def choose(n):
        loc('[data-id=case'+n+']').click()
        wait("n=>selected?.id==='d-case'+n&&!selected.localReply&&!$('rewrite').disabled",arg=n)
    choose('04')
    warning,action,editor=loc('#reply-language-warning'),loc('#language-rewrite'),loc('#editor')
    assert editor.input_value()==old and warning.is_visible()
    assert '中文' in warning.inner_text() and '英语' in warning.inner_text()
    assert action.inner_text()=='按英语重新起草'
    assert '正文已保存' in loc('#save-state').inner_text() and js('inputs===0')
    assert js("['editor','rewrite-old','rewrite-new','thread-messages','confirm-body'].every(id=>!$(id).translate)")
    assert not js("fixture.calls.some(c=>c.path.endsWith('/rewrite-jobs')||c.path.startsWith('/review/drafts/')&&c.method==='PUT')")
    page.screenshot(path=out/'old-draft.png')
    loc('#send').click()
    loc('#confirmation').wait_for()
    assert loc('#confirm-language-warning').is_visible() and loc('#confirm-body').inner_text()==old
    loc('#cancel').click()
    print('PASS Existing Chinese Gmail text is labelled, including in final review. Default tracking does not imply an edited body.')
    choose('02')
    assert warning.is_hidden() and action.is_hidden()
    js("fixture.hold('/review/threads/case04/prepare-reply','POST')")
    loc('[data-id=case04]').click()
    wait("selected?.savedSnapshot")
    assert warning.is_visible() and action.is_hidden()
    js("fixture.release('POST /review/threads/case04/prepare-reply')")
    wait("!$('language-rewrite').disabled")
    assert editor.input_value()==old
    open_reply_options(page)
    loc('#reply-language').select_option('zh')
    loc('#options-toggle').click()
    js('v=>fixture.inbox[3].rewrite=v',flags(old,'zh'))
    action.click()
    loc('#rewrite-preview').wait_for()
    assert js("fixture.calls.filter(c=>c.path.endsWith('/rewrite-jobs')).at(-1).body.reply_language==='zh'")
    loc('#rewrite-keep').click()
    choose('02');choose('04')
    assert action.inner_text()=='按英语重新起草'
    print('PASS Cached mismatch survives re-entry. Explicit language is scoped to the selected message.')
    js("fixture.inbox[3].rewrite={...oldView,language_mismatch:false,target_reply_language:'zh'}")
    action.click()
    wait("!$('rewrite').disabled&&$('save-state').textContent.includes('未通过核对')")
    assert loc('#rewrite-preview').is_hidden() and editor.input_value()==old
    js("fixture.inbox[3].rewrite=english")
    action.click()
    loc('#rewrite-preview').wait_for()
    assert editor.input_value()==old and loc('#rewrite-new').inner_text()==new
    assert js("fixture.calls.filter(c=>c.path.endsWith('/rewrite-jobs')).at(-1).body.reply_language==='auto'")
    loc('#rewrite-apply').click()
    assert editor.input_value()==new and warning.is_hidden() and js('inputs===0 && dirty()')
    assert not js("fixture.calls.some(c=>c.path.startsWith('/review/drafts/')&&c.method==='PUT')")
    print('PASS Auto rejects wrong target, only applying the comparison changes the editor without saving.')
    js("window.badRead=true")
    loc('#save').click()
    wait("$('save-state').textContent.includes('回读')")
    assert editor.input_value()==new and js('dirty()')
    js("window.badRead=false")
    loc('#save').click()
    wait("!dirty()&&!savePromise")
    choose('02');choose('04')
    assert editor.input_value()==new and warning.is_hidden() and loc('#reply-language').input_value()=='auto'
    page.screenshot(path=out/'english-reopened.png')
    print('PASS Wrong-language readback never replaces local text. Correct save and reopen retain English.')
    js("fixture.hold('/review/rewrite-jobs/synthetic','GET')")
    open_reply_options(page);loc('#rewrite').click()
    wait("fixture.waiters.has('GET /review/rewrite-jobs/synthetic')")
    editor.fill('My unsaved edit while waiting.')
    js("fixture.release('GET /review/rewrite-jobs/synthetic')")
    loc('#view-rewrite').wait_for()
    assert editor.input_value()=='My unsaved edit while waiting.' and loc('#rewrite-preview').is_hidden()
    assert not js("fixture.calls.some(c=>c.path.endsWith('/send'))") and not errors,errors
    print('PASS Late rewrite preserves unsaved edits. No actual send or script errors.')
