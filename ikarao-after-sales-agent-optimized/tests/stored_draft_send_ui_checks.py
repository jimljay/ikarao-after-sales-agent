"""Stored-draft verification and send review, using the real UI and fake routes."""
import argparse
from pathlib import Path

from browser_fixture import synthetic_page


root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--output', type=Path, required=True)
out = parser.parse_args().output.resolve()
out.mkdir(exist_ok=True, parents=True)
fixtures = '\n'.join((root / 'tests' / name).read_text() for name in
                     ('workbench_ui_fixture.js', 'fast_reply_ui_fixture.js'))
html = (root / 'app/static/workbench.html').read_text().replace(
    '/*__FEATURES__*/', (root / 'app/static/workbench_features.js').read_text())
html = html.replace('<script nonce="__NONCE__">', '<script>' + fixtures.replace('</script>', r'<\/script>') +
                    '</script><script>', 1)
html = html.replace('\ninit();', '\nbootFastInbox();')
url = 'https://fixture.test/workbench'
external = []


def offline(route):
    if route.request.url == url:
        return route.fulfill(content_type='text/html', body=html)
    external.append(route.request.url)
    route.abort()


with synthetic_page(out, viewport={'width': 1440, 'height': 820}) as page:
    page.set_default_timeout(6000)
    page.route('**/*', offline)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_function("selected?.thread_id==='case01'&&!selected.fromList")
    page.evaluate(r"""() => {
      const original = window.fetch;
      const json = (data, status=200) => new Response(JSON.stringify(data), {status});
      window.actions = [];
      window.scenario = new Map();
      window.releaseVerification = null;
      window.fetch = async (path, options={}) => {
        const url = new URL(path, location.href);
        const pathName = url.pathname;
        if(pathName.startsWith('/review/working-text/')&&options.method==='PUT'){
          actions.push({step:'working-text',method:options.method});
          return json({edit_id:JSON.parse(options.body).edit_id});
        }
        const id = pathName.match(/(?:threads\/|drafts\/d-)(case\d+)/)?.[1];
        const entry = fx.inbox.find(item => item.thread.thread_id === id);
        if (!entry) return original(path, options);
        const draft = { ...entry.thread, id:'d-'+id, revision:'rev-'+id, to:entry.email,
                        stale:false, body:entry.body, reply_body:entry.body };
        const method = options.method || 'GET';
        const step = pathName.split('/').at(-1);
        actions.push({id, step, method, opening:url.searchParams.has('opening')});
        if (step === 'send') throw Error('A send request is forbidden in this fixture');
        if (step === 'prepare-reply' && id !== 'case01') {
          const provisional = {body:entry.body, language:'en', message_id:entry.thread.latest_customer_message_id};
          if (id === 'case11') return json({status:'paused', stored_only:true, thread:entry.thread,
                                           provisional:{...provisional,body:''}});
          const storedReview={thread_id:id,message_id:provisional.message_id,snapshot_id:'a'.repeat(32)};
          return json({status:'preparing', stored_only:id!=='case09', thread:entry.thread,
                       stored_review:id==='case09'?null:storedReview,
                       verification_required:true, provisional:{...provisional,draft_id:draft.id,
                       source:id==='case03'?'generated':'last_saved'}});
        }
        if (step === 'verified-draft') {
          const mode = scenario.get(id);
          if (mode === 'timeout') return json({detail:'云端核验超时'}, 504);
          if (mode === 'conflict') return json({detail:'草稿或来信已变化'}, 409);
          if (mode === 'hold') await new Promise(resolve => {window.releaseVerification=resolve});
          if (mode === 'different') draft.body=draft.reply_body='A newer version from Gmail.';
          const composer=id==='case09'?{}:{composer:{uploads:[],tracking:false,staged_uploads:[]}};
          return json({status:'ready',draft,...composer});
        }
        if (step === 'prepare-send') {
          const body=JSON.parse(options.body);
          if(id!=='case09'&&id!=='case11'){
            if(body.stored_review?.thread_id!==id || body.stored_review?.message_id!==entry.thread.latest_customer_message_id ||
                Object.hasOwn(body,'revision'))throw Error('Direct review did not bind the local draft.');
            const mode = scenario.get(id);
            if (mode === 'timeout') return json({detail:'审核超时'}, 504);
            if (mode === 'conflict') return json({detail:'草稿或来信已变化'}, 409);
            if (mode === 'different') return json({status:'draft_changed',
              draft:{...draft,body:'A newer version from Gmail.',reply_body:'A newer version from Gmail.'},
              composer:{uploads:[],staged_uploads:[],tracking:false}});
            if (mode === 'hold') await new Promise(resolve => {window.releaseVerification=resolve});
          }
          return json({token:'fixture-only',draft:{...draft,body:body.body,reply_body:body.body}});
        }
        if (step === 'manual-draft') return json({draft,existing:false});
        return original(path, options);
      };
      for (const item of fx.inbox.slice(1,10)) item.body='Saved draft for '+item.thread.thread_id+'.';
    }""")
    wait = page.wait_for_function
    browser = page.evaluate

    def open_case(number):
        case = f'case{number:02}'
        page.locator(f'[data-id={case}]').click()
        wait("id => selected?.thread_id === id && !selected.fromList", arg=case)
        return case

    def counts(case, step):
        return browser("([id, step]) => actions.filter(x => x.id===id && x.step===step).length", [case, step])

    def click(button):
        page.locator('#' + button).click()

    def mode(case, condition):
        browser("([id,mode]) => scenario.set(id,mode)", [case, condition])

    def pending(case):
        wait("id => selected.thread_id===id && Boolean(selected.storedReview) && !$('send').disabled", arg=case)
        assert counts(case, 'verified-draft') == 0
        assert page.locator('#verify-draft').is_hidden()
        assert page.locator('#editor').is_editable()

    case = open_case(2)
    pending(case)
    page.locator('#editor').fill('My direct edit should remain intact.')
    wait("actions.some(x=>x.step==='working-text')")
    click('send')
    wait("$('confirmation').open")
    assert counts(case, 'prepare-send') == 1
    assert counts(case, 'verified-draft') == counts(case, 'composer') == counts(case, 'manual-draft') == 0
    assert page.locator('#editor').input_value() == 'My direct edit should remain intact.'
    browser("$('confirmation').close()")

    case = open_case(3)
    pending(case)
    browser("() => {$('send').click(); $('send').click()}")
    wait("$('confirmation').open")
    assert counts(case, 'verified-draft') == 0
    assert counts(case, 'prepare-send') == 1
    assert counts(case, 'composer') == 0
    browser("$('confirmation').close()")

    case = open_case(4)
    pending(case)
    mode(case, 'timeout')
    click('send')
    wait("!$('send').disabled && !$('send').hasAttribute('aria-busy')")
    assert counts(case, 'prepare-send') == 1
    assert counts(case, 'verified-draft') == 0
    mode(case, 'ok')
    click('send')
    wait("$('confirmation').open")
    assert counts(case, 'prepare-send') == 2
    browser("$('confirmation').close()")

    case = open_case(5)
    pending(case)
    mode(case, 'conflict')
    page.locator('#editor').fill('My existing unsaved edit.')
    click('send')
    wait("!$('send').hasAttribute('aria-busy')")
    assert page.locator('#editor').input_value() == 'My existing unsaved edit.'
    assert counts(case, 'prepare-send') == 1
    mode(case, 'different')
    click('send')
    wait("Boolean(savedAlternative)")
    assert page.locator('#editor').input_value() == 'My existing unsaved edit.'
    assert not browser("$('confirmation').open")
    browser("$('opening-cancel').click()")

    case = open_case(6)
    pending(case)
    mode(case, 'hold')
    click('send')
    wait("typeof releaseVerification==='function'")
    # Invalidate the view as a programmatic navigation can do while review is in flight.
    browser("() => {++opening;setBusy(false)}")
    other = open_case(7)
    pending(other)
    browser("releaseVerification()")
    wait("!$('send').hasAttribute('aria-busy')")
    assert counts(case, 'prepare-send') == 1 and counts(other, 'prepare-send') == 0
    assert not browser("$('confirmation').open")
    assert page.locator('#editor').input_value() == 'Saved draft for case07.'

    case = open_case(8)
    pending(case)
    mode(case, 'different')
    click('send')
    wait("$('opening-conflict').open && !$('send').hasAttribute('aria-busy')")
    assert counts(case, 'prepare-send') == 1
    assert not browser("$('confirmation').open")
    assert page.locator('#editor').input_value() == 'Saved draft for case08.'
    browser("$('opening-cancel').click()")

    case = open_case(9)
    wait("selected?.revision==='rev-case09' && !$('send').disabled")
    assert browser("actions.some(x=>x.id==='case09'&&x.step==='verified-draft'&&x.opening)")
    click('send')
    wait("$('confirmation').open")
    assert counts(case, 'verified-draft') == counts(case, 'prepare-send') == 1
    browser("$('confirmation').close()")

    case = open_case(11)
    wait("selected?.localReply && !selected.verifying")
    page.locator('#editor').fill('New reply typed here.')
    click('send')
    wait("$('confirmation').open")
    assert counts(case, 'verified-draft') == 0
    assert counts(case, 'manual-draft') == counts(case, 'prepare-send') == 1
    assert browser("actions.every(x=>x.step!=='send')")
    assert not errors and not external, (errors, external)
    print('PASS stored and new drafts, open without verification, explicit and one-click review, retry, conflict, navigation, and normal mode; zero sends')
