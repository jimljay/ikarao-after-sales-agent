"""Offline language selection and stale response checks on synthetic workbench mail."""
import argparse
import sys
from pathlib import Path
from browser_fixture import synthetic_page, open_reply_options

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from app.reply_quality import review_quality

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
with synthetic_page(out, viewport={'width':1440,'height':900},locale='zh-CN') as page:
    page.set_default_timeout(4500)
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route('**/*',lambda r:r.fulfill(content_type='text/html',body=html)
               if r.request.url=='http://fixture.test/workbench' else r.abort())
    page.goto('http://fixture.test/workbench')
    loc, js, wait = page.locator, page.evaluate, page.wait_for_function
    wait("selected?.thread_id==='case01'&&!selected.fromList")
    choice, auto, editor = loc('#reply-language'), loc('#reply-language-auto'), loc('#editor')
    def click(number):
        loc('[data-id=case'+number+']').click()
    def payload():
        return js("fixture.calls.filter(c=>c.path.endsWith('/rewrite-jobs')).at(-1).body.reply_language")
    js(r"""()=>{
      const v=fixture.inbox[3];
      v.thread.turns[0].body='Hallo, na een nieuwe wifi-verbinding werken mijn gratis liedjes niet meer. Hoe kan ik dit oplossen?\n\n> Please check your subscription on the settings screen.';
      v.body='An English draft from an earlier review.';
      v.thread.customer_language='nl';v.thread.target_reply_language='en';
      v.thread.reply_language='en';v.thread.language_mismatch=true;
      v.rewrite={body:'Bedankt voor uw bericht. We helpen u graag verder.\n\nBest regards,\nIkarao Team',target_reply_language:'nl',customer_language:'nl',language_mismatch:false};
    }""")
    click('04')
    wait("selected?.id==='d-case04'&&!$('rewrite').disabled")
    assert choice.input_value()=='auto' and '荷兰语' in auto.text_content(),auto.text_content()
    assert loc('#reply-language-warning').is_visible() and editor.input_value().startswith('An English')
    assert js("fixture.calls.filter(c=>c.path.endsWith('/prepare-reply')).every(c=>!c.body.reply_language||c.body.reply_language==='auto')")
    # A browser-restored form value lacks an explicit selection on this message.
    js("$('reply-language').value='en'")
    open_reply_options(page)
    loc('#rewrite').click()
    loc('#rewrite-preview').wait_for()
    assert payload()=='auto' and choice.input_value()=='auto'
    loc('#rewrite-apply').click()
    assert editor.input_value().startswith('Bedankt') and not loc('#reply-language-warning').is_visible()
    print('PASS Customer language beats old draft target. Auto remains auto. Only explicit adoption changes text.')
    open_reply_options(page)
    choice.select_option('en')
    js("fixture.hold('/review/rewrite-jobs/synthetic','GET')")
    open_reply_options(page)
    loc('#rewrite').click()
    wait("fixture.waiters.has('GET /review/rewrite-jobs/synthetic')")
    assert payload()=='en'
    editor.fill('Human text written during rewrite')
    open_reply_options(page)
    choice.select_option('de')
    js("fixture.release('GET /review/rewrite-jobs/synthetic')")
    wait("!$('rewrite').disabled")
    assert not loc('#view-rewrite').is_visible() and not loc('#rewrite-preview').is_visible()
    assert editor.input_value()=='Human text written during rewrite' and choice.input_value()=='de'
    print('PASS Changing the explicit language discards an obsolete job without replacing a human edit')
    js("fixture.inbox[3].rewrite={body:'Die Antwort ist auf Deutsch.',target_reply_language:'de',customer_language:'nl'}")
    open_reply_options(page)
    loc('#rewrite').click()
    loc('#rewrite-preview').wait_for()
    assert payload()=='de'
    loc('#rewrite-keep').click()
    assert editor.input_value()=='Human text written during rewrite'
    click('02')
    wait("selected?.id==='d-case02'")
    assert choice.input_value()=='auto'
    js("fixture.hold('/review/threads/case04/prepare-reply','POST')")
    click('04')
    wait("selected?.savedSnapshot")
    assert choice.input_value()=='auto' and auto.text_content()=='跟随客户语言'
    open_reply_options(page)
    choice.select_option('fr')
    editor.fill('Manually edited before the real draft arrived')
    js("fixture.release('POST /review/threads/case04/prepare-reply')")
    loc('#compare-existing').wait_for()
    assert choice.input_value()=='fr' and '荷兰语' in auto.text_content()
    assert editor.input_value()=='Manually edited before the real draft arrived'
    print('PASS Switching threads isolates choices and cached metadata. Late live data preserves manual edits and choice.')
    loc('#compare-existing').click()
    loc('#opening-use-saved').click()
    wait("!$('rewrite').disabled")
    assert choice.input_value()=='fr'
    js("fixture.inbox[3].rewrite={body:'A mismatched result',target_reply_language:'fr',language_mismatch:true}")
    open_reply_options(page)
    loc('#rewrite').click()
    wait("!$('rewrite').disabled&&$('save-state').textContent.includes('未通过核对')")
    assert payload()=='fr' and not loc('#rewrite-preview').is_visible()
    assert editor.input_value().startswith('An English')
    print('PASS A failed language check cannot be applied or silently replace an existing draft')
    for code in ['auto','de','en','es','fr','it','pt','nl','zh','ja','ko']:
        open_reply_options(page)
        choice.select_option(code)
        js("code=>fixture.inbox[3].rewrite={body:'Synthetic language routing test',customer_language:'nl',target_reply_language:code==='auto'?'nl':code}",code)
        open_reply_options(page)
        loc('#rewrite').click()
        loc('#rewrite-preview').wait_for()
        assert payload()==code and choice.input_value()==code
        loc('#rewrite-keep').click()
    print('PASS All ten explicit language codes and automatic follow are passed through unchanged')
    click('04')
    wait("selected?.id==='d-case04'&&!$('rewrite').disabled")
    assert choice.input_value()=='ko'
    js("()=>{const t=fixture.inbox[3].thread;t.turns.push({id:'next04',sender:'case04@example.test',body:'Bonjour, merci !'});t.latest_customer_message_id='next04';t.customer_language='fr';return load()}")
    click('04')
    wait("selected?.latest_customer_message_id==='next04'&&!$('rewrite').disabled")
    assert choice.input_value()=='auto' and '法语' in auto.text_content()
    print('PASS Same-message reselect retains the choice. A new turn on the same thread resets to follow.')
    click('03')
    wait("selected?.thread_id==='case03'&&!selected.fromList")
    assert choice.input_value()=='auto'
    turns=js("fixture.inbox[3].thread.turns.slice(0,1)")
    turns[0].update(id='message06',sender='case06@example.test')
    signoff='\n\nBest regards,\nIkarao Team'
    english='Thank you for your message. We are happy to help you check the connection.'+signoff
    dutch='Bedankt voor uw bericht. We helpen u graag verder.'+signoff
    def quality(body, language='auto'):
        return review_quality({'turns':turns,'body':body},language)
    old, correct, override=quality(english), quality(dutch), quality(english,'en')
    assert old['customer_language']=='nl' and old['language_mismatch']
    assert not correct['language_mismatch'] and not override['language_mismatch']
    js("""([turns,body,flags,rewrite])=>{
        const v=fixture.inbox[5];v.thread.turns=turns;v.body=body;v.flags=flags;v.rewrite=rewrite;
    }""",[turns,english,old,dict(correct,body=dutch)])
    click('06')
    wait("selected?.id==='d-case06'&&!$('rewrite').disabled")
    assert choice.input_value()=='auto' and '荷兰语' in auto.text_content()
    assert loc('#reply-language-warning').is_visible() and editor.input_value()==english
    page.screenshot(path=str(out/'dutch-review.png'))
    open_reply_options(page)
    loc('#rewrite').click()
    loc('#rewrite-apply').click()
    assert payload()=='auto' and editor.input_value()==dutch and not loc('#reply-language-warning').is_visible()
    js("r=>fixture.inbox[5].rewrite=r",dict(override,body=english))
    open_reply_options(page)
    choice.select_option('en')
    open_reply_options(page)
    loc('#rewrite').click()
    loc('#rewrite-keep').click()
    assert payload()=='en' and choice.input_value()=='en' and '荷兰语' in auto.text_content()
    assert editor.input_value()==dutch
    print('PASS Live review_quality on synthetic Dutch mail with quoted English, fixed signature and explicit English override')
    assert not js("fixture.calls.some(c=>c.path.endsWith('/send')||c.path.endsWith('/manual-draft')||c.method==='PUT')")
    js("()=>{const v=fixture.inbox[3];v.thread.customer_language='';v.thread.target_reply_language='en';v.flags={customer_language:'',target_reply_language:'en'}}")
    click('04')
    wait("selected?.id==='d-case04'&&!$('rewrite').disabled")
    assert choice.input_value()=='auto' and auto.text_content()=='跟随客户语言',auto.text_content()
    print('PASS Unknown customer language uses neutral follow label even when an older draft has a target')
    assert not errors, errors
