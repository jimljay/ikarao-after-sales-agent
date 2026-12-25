"""Exercise the real workbench with 20 isolated synthetic threads and controllable slow responses."""
import argparse
import json
import time
from pathlib import Path
from browser_fixture import synthetic_page, open_reply_options

root=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser();parser.add_argument('--output',required=True)
out=Path(parser.parse_args().output).resolve();out.mkdir(exist_ok=True,parents=True)
html=(root/'app/static/workbench.html').read_text().replace('/*__FEATURES__*/',(root/'app/static/workbench_features.js').read_text())
fixtures='\n'.join((root/'tests'/f).read_text() for f in ['workbench_ui_fixture.js','fast_reply_ui_fixture.js']).replace('</script>','<\\/script>')
html=html.replace('<script nonce="__NONCE__">','<script>'+fixtures+'</script><script>',1).replace('\ninit();','\nbootFastInbox();')
path=out/'workbench.html';path.write_text(html)
checks=[];timings={};errors=[]
with synthetic_page(out, viewport={'width':1440,'height':900}, locale='zh-CN') as page:
    page.set_default_timeout(5000)
    page.on('pageerror',lambda exc:errors.append(str(exc)))
    def offline_route(route):
        if route.request.url.split('#')[0]=='http://fixture.test/workbench':
            route.fulfill(content_type='text/html',body=html)
        else:
            route.abort()
    page.route('**/*',offline_route)
    editor=page.locator('#editor')
    def ready(tid):
        page.wait_for_function('id=>selected?.thread_id===id && !document.querySelector(".compose").classList.contains("reply-empty")',arg=tid)
        assert editor.is_editable()
    def click(tid):page.locator('[data-id="'+tid+'"]').click()
    def hold(key,method='POST'):page.evaluate('([path,m])=>fixture.hold(path,m)',[key,method])
    def release(key,method='POST'):page.evaluate('k=>fixture.release(k)',method+' '+key)
    def count(ends):return page.evaluate('s=>fixture.calls.filter(c=>c.path.endsWith(s)).length',ends)
    def measure(label,start):
        elapsed=round(time.monotonic()-start,3);assert elapsed<3,(label,elapsed);timings[label]=elapsed
    # Open the empty editor immediately, even while checking saved drafts.
    start=time.monotonic();page.goto('http://fixture.test/workbench#slow');ready('case01');measure('default selection, held server',start)
    assert editor.input_value()=='' and page.locator('#drafting-indicator').is_visible() and page.locator('#send').is_disabled()
    editor.press_sequentially('Edited before opening finished')
    assert editor.input_value()=='Edited before opening finished\n\nBest regards,\nIkarao Team'
    assert editor.evaluate('e=>e.selectionStart')==len('Edited before opening finished')
    assert '已保存到本机' in page.locator('#save-state').inner_text();release('/review/threads/case01/prepare-reply')
    page.wait_for_function("selected.latest_customer_message_id==='message01'&&!selected.fromList")
    assert editor.input_value()=='Edited before opening finished\n\nBest regards,\nIkarao Team'
    checks.append('Default selection and edited text survive delayed provisional result')
    hold('/review/threads/case20/prepare-reply');start=time.monotonic();click('case20');ready('case20');measure('20th row, held server',start)
    assert 'Edited before' not in editor.input_value()
    start=time.monotonic();click('case02');ready('case02');measure('2nd row, saved draft',start)
    assert 'audio dropout' in editor.input_value()
    release('/review/threads/case20/prepare-reply');page.wait_for_timeout(70)
    assert 'audio dropout' in editor.input_value() and 'case02' in page.locator('#recipient').inner_text()
    checks.append('20th to 2nd row keeps correct draft and recipient when row 20 arrives late')
    # Each file carries its own outcome. A retry does not touch the reply.
    assert page.locator('.inbound-file').count()==3
    assert page.locator('.file-retry').count()==1
    assert '不支持解析' in page.locator('.inbound-file').nth(1).inner_text()
    page.screenshot(path=str(out/'attachments-desktop.png'))
    editor.fill('Keep my edits while retrying.')
    hold('/review/threads/case02/retry-attachments');page.locator('.file-retry').click()
    assert editor.is_editable() and page.locator('.file-retry').is_disabled()
    editor.fill('Updated during attachment retry.')
    release('/review/threads/case02/retry-attachments')
    page.wait_for_function("document.querySelectorAll('.file-retry').length===0")
    assert editor.input_value()=='Updated during attachment retry.' and not page.locator('dialog[open]').count()
    checks.append('Stored draft opens through mixed unread files; only retryable file has an action; retry leaves edits intact')
    # Search in the archive for a pending old mail. Fail the opener deliberately.
    page.evaluate("changeTab('archive')");page.locator('#search').fill('case17');page.locator('#search').press('Enter')
    page.evaluate("fixture.openError='case17'");start=time.monotonic();click('case17');ready('case17');measure('searched old pending mail, failed server',start)
    assert editor.input_value()=='' and not page.locator('#drafting-indicator').is_visible() and page.locator('#send').is_disabled()
    editor.fill('Reply for the older selected mail.')
    page.locator('#send').click();page.wait_for_selector('#confirmation[open]')
    assert page.locator('#confirm-body').inner_text()=='Reply for the older selected mail.\n\nBest regards,\nIkarao Team'
    assert count('/case17/manual-draft')==1 and count('/d-case17/prepare-send')==1
    assert not page.evaluate("fixture.calls.some(c=>c.method==='PUT'&&c.path==='/review/drafts/d-case17')")
    page.locator('#cancel').click()
    assert not count('/send')
    checks.append('Archive search uses clicked identity; failed opener still allows manual typing and direct human preview without Save')
    # Late saved draft after editing requires an explicit choice; opening it must not persist local edits.
    page.evaluate("changeTab('drafts')");hold('/review/threads/case20/prepare-reply')
    click('case20');ready('case20');editor.fill('Current local choice for case20.')
    release('/review/threads/case20/prepare-reply');page.locator('#compare-existing').wait_for()
    assert editor.input_value()=='Current local choice for case20.\n\nBest regards,\nIkarao Team'
    page.locator('#compare-existing').click();page.wait_for_selector('#opening-conflict[open]')
    assert 'Previously saved reply for case20' in page.locator('#opening-saved').inner_text()
    page.locator('#opening-use-edited').click()
    page.wait_for_function("fixture.inbox[19].body==='Current local choice for case20.\\n\\nBest regards,\\nIkarao Team'")
    page.wait_for_function("!document.getElementById('skip-reply').disabled")
    assert page.locator('#thread-messages > article .email-body').inner_text()=='I have a question about my speaker.'
    checks.append('Adopting and saving a manual edit retains its verified original and disposition binding')
    # Cached saved text remains first choice if the live lookup only returns an acknowledgement.
    click('case03');ready('case03');page.evaluate("fixture.provisionalOnly='case02'")
    click('case02');ready('case02');page.wait_for_function("selected.localReply && !selected.fromList")
    assert 'audio dropout' in editor.input_value()
    assert '已保存草稿' in page.locator('#save-state').inner_text()
    checks.append('An empty server provisional cannot displace a saved same-message draft')
    # Both clicks run in one event loop turn. The later selection wins before either network response.
    page.evaluate("()=>{document.querySelector('[data-id=case20]').click();document.querySelector('[data-id=case04]').click()}")
    ready('case04');assert 'case04' in page.locator('#recipient').inner_text()
    checks.append('The last click also wins when two row events run in the same task')
    page.evaluate("fixture.emptyReady='case05'");click('case05');ready('case05')
    editor.fill('Explicit saved text for case05.')
    page.wait_for_function("fixture.inbox[4].body==='Explicit saved text for case05.\\n\\nBest regards,\\nIkarao Team'")
    click('case04');ready('case04');click('case05');ready('case05')
    assert editor.input_value()=='Explicit saved text for case05.\n\nBest regards,\nIkarao Team'
    for edited in ['Explicit saved text for case05.\n\nLin', 'Explicit saved text for case05.']:
        editor.fill(edited)
        page.locator('#send').click();page.wait_for_selector('#confirmation[open]')
        assert page.locator('#confirm-body').inner_text()==edited
        page.locator('#cancel').click()
        page.wait_for_function('value=>fixture.inbox[4].body===value',arg=edited)
        click('case04');ready('case04');click('case05');ready('case05')
        assert editor.input_value()==edited
    checks.append('Manual signature replacement and deletion survive preview, autosave and reopening')
    checks.append('An empty stored draft opens with a writable empty editor and autosaves after typing')
    # Return to the same thread after two other messages while its previous visit's model job is pending.
    hold('/review/jobs/job-case08','GET');page.evaluate("fixture.jobThread='case08'")
    for index,tid in enumerate(['case08','case09','case10','case08']):
        start=time.monotonic();click(tid);ready(tid);measure('rapid jump '+str(index+1)+' '+tid,start)
        if index==0:
            page.wait_for_function("fixture.calls.some(c=>c.path==='/review/jobs/job-case08')")
            page.evaluate("fixture.jobThread=''")
    editor.fill('New edit on the second visit.');release('/review/jobs/job-case08','GET');page.wait_for_timeout(80)
    assert editor.input_value()=='New edit on the second visit.\n\nBest regards,\nIkarao Team' and not count('/drafts/d-case08')
    checks.append('A→B→C→A refuses the completed job from the earlier visit to A')
    hold('/review/threads/case08/manual-draft');page.locator('#send').click()
    page.wait_for_function("fixture.calls.some(c=>c.path==='/review/threads/case08/manual-draft')")
    click('case11');ready('case11');assert page.locator('#send').is_disabled();editor.fill('Current case11 reply.');assert page.locator('#send').is_enabled()
    release('/review/threads/case08/manual-draft');page.wait_for_timeout(80)
    assert not page.locator('#confirmation[open]').count()
    assert 'case11' in page.locator('#recipient').inner_text()
    checks.append('A late preview binding cannot open a confirmation or disable actions on the next message')
    # The desk uses Chinese. The outgoing language is scoped to the selected customer message.
    choice=page.locator('#reply-language')
    page.evaluate("""()=>{const v=fixture.inbox[11];v.thread.turns[0].body='谢谢你！';v.provisional={language:'zh',body:'不客气，很高兴能帮到您。',message_id:'message12'}}""")
    click('case12');ready('case12');assert editor.input_value()=='' and choice.input_value()=='auto'
    assert '中文' in page.locator('#reply-language-auto').text_content()
    hold('/review/threads/case13/prepare-reply');click('case13');ready('case13')
    assert choice.input_value()=='auto' and editor.input_value()=='' and page.locator('#send').is_disabled()
    open_reply_options(page)
    choice.select_option('zh');editor.fill('Keep my English edits for case13.')
    release('/review/threads/case13/prepare-reply');page.wait_for_function("selected?.fromList===false")
    assert choice.input_value()=='zh' and editor.input_value()=='Keep my English edits for case13.\n\nBest regards,\nIkarao Team'
    checks.append('A cold opening has no sendable fallback, and an explicit language choice survives a late response')
    hold('/review/threads/case12/prepare-reply');click('case12');ready('case12')
    assert editor.input_value()=='' and choice.input_value()=='auto'
    click('case14');ready('case14');release('/review/threads/case12/prepare-reply')
    assert editor.input_value()=='' and choice.input_value()=='auto'
    checks.append('A prior unsaved Chinese acknowledgement is not shown as a saved draft; the next English selection resets the rewrite choice')
    page.evaluate("""()=>{const v=fixture.inbox[14];v.body='此前由客服保存的中文正文。';v.thread.customer_language='en';v.thread.target_reply_language='en';v.thread.language_mismatch=true}""")
    click('case15');ready('case15')
    assert editor.input_value()=='此前由客服保存的中文正文。' and page.locator('#reply-language-warning').is_visible()
    assert choice.input_value()=='auto' and '英语' in page.locator('#reply-language-auto').text_content()
    open_reply_options(page)
    choice.select_option('en');assert editor.input_value()=='此前由客服保存的中文正文。'
    editor.fill('My English review of this saved draft.');assert not page.locator('#reply-language-warning').is_visible()
    checks.append('A mismatched saved manual body remains intact with a server-confirmed warning; choosing a target never translates or saves')
    # A previously empty profile for the same message must revalidate on the next selection.
    click('case16');ready('case16');page.wait_for_function("document.getElementById('profile-email').textContent==='case16@example.test'")
    assert not page.locator('.consultation-chip').count()
    click('case17');ready('case17')
    page.evaluate("""()=>{const v=fixture.inbox[15];v.thread.subject='Break X2 vs Shell S3';
      v.thread.turns[0].body='Could you compare these two?';v.inquiry={latest_message_id:'message16',models:['Break X2','Shell S3','break  x2'],source:{method:'llm_inquiry',message_id:'message16'}};return load()}""")
    hold('/review/threads/case16/prepare-reply');hold('/review/threads/case16/customer-profile','GET');click('case16');ready('case16')
    assert page.locator('#inquiry-pending').is_visible() and not page.locator('.consultation-chip').count()
    release('/review/threads/case16/customer-profile','GET')
    page.wait_for_function("selected?.thread_id==='case16' && document.querySelectorAll('.consultation-chip').length===2")
    assert page.locator('.consultation-chip').all_text_contents()==['Break X2','Shell S3']
    assert page.locator('#customer-profile-view dd').all_text_contents()==['—']*5
    release('/review/threads/case16/prepare-reply');page.wait_for_function("selected.fromList===false")
    assert page.locator('.consultation-chip').all_text_contents()==['Break X2','Shell S3']
    page.screenshot(path=str(out/'subject-only-models.png'))
    checks.append('Reopened empty cache fetches subject-only models even when opening the mail is slow; two distinct models share one box, missing SN and order retain placeholders')
    click('case17');ready('case17');assert not page.locator('.consultation-chip').count()
    page.evaluate("""()=>{const v=fixture.inbox[15];v.thread.turns.push({id:'case16-new',sender:v.email,body:'Actually, I am asking about Shell S2.'});
      v.thread.latest_customer_message_id='case16-new';v.inquiry={models:['Shell S2'],latest_message_id:'case16-new'};return load()}""")
    click('case16');ready('case16');page.wait_for_function("document.querySelector('.consultation-chip')?.textContent==='Shell S2'")
    assert page.locator('.consultation-chip').count()==1
    checks.append('A new explicit device replaces the old subject comparison; switching mail clears the former chips')
    # Finish a selected worker job while the editor is empty; do not expose any provisional greeting.
    page.evaluate("""()=>{const v=fixture.inbox[5];v.thread.subject='Re: Echo Tab';v.thread.turns[0].body='Photos of the S/N attached. Can Echo be used in Mic mode?';
      v.thread.turns[0].attachments=[{filename:'serial-label.jpg'}];v.provisional={body:'Thanks for sending the serial-number photo.',language:'en',message_id:'message06'};v.inquiry={models:['Break X1'],latest_message_id:'message06'};fixture.jobThread='case06';return load()}""")
    hold('/review/jobs/job-case06','GET');click('case06');ready('case06')
    page.wait_for_function("fixture.waiters.has('GET /review/jobs/job-case06')")
    assert editor.input_value()=='' and page.locator('#drafting-indicator').is_visible() and page.locator('#send').is_disabled()
    page.screenshot(path=str(out/'waiting-spinner.png'))
    release('/review/jobs/job-case06','GET');page.wait_for_function("selected?.id==='d-case06'")
    assert editor.input_value()=='Old job reply\n\nBest regards,\nIkarao Team' and not page.locator('#drafting-indicator').is_visible()
    checks.append('The selected worker completion replaces an empty editor with its real body and stops the spinner')
    # Opening a generated local replacement does not commit it as a saved draft.
    page.evaluate("()=>{const v=fixture.inbox[18];v.body='Proposed reply based on the actual customer question.';v.flags={legacy_machine_placeholder:true,saved:false}}")
    click('case19');ready('case19');page.wait_for_function("selected?.saved===false")
    assert editor.is_editable() and 'Proposed reply based on the actual customer question.' in editor.input_value()
    assert not page.evaluate("fixture.calls.some(c=>c.method==='PUT' && c.path==='/review/drafts/d-case19')")
    checks.append('Opening a replacement for a legacy machine greeting leaves it editable without a draft write')
    # Late classification from an old pending list, then direct archive entry.
    page.evaluate("fixture.notice='case18'")
    click('case18');page.wait_for_function("selected?.reply_state==='notice'")
    assert not editor.is_visible() and not page.locator('#customer-profile-panel').is_visible()
    assert '系统通知'==page.locator('#conversation-label').inner_text() and '通'==page.locator('#thread-messages .avatar').first.inner_text()
    assert not page.locator('#thread-messages .customer-history').count()
    assert not page.evaluate("fixture.calls.some(c=>c.path.startsWith('/review/threads/case18/customer-profile'))")
    page.evaluate("fixture.inbox[17].state='notice'");page.evaluate("changeTab('archive')")
    opens=count('/prepare-reply');click('case18');page.wait_for_function("selected?.reply_state==='notice'")
    assert count('/prepare-reply')==opens and not editor.is_visible()
    checks.append('Archive notices and stale pending notices are read-only without customer identity, history or profile lookup')
    # Skip/undo uses the customer message ID and only advances after the server accepts.
    page.evaluate("changeTab('drafts')");click('case03');ready('case03');editor.fill('Keep these changes if skipping fails.')
    page.evaluate('fixture.failDisposition=true');page.locator('#skip-reply').click();page.get_by_role('button',name='确认不回复',exact=True).click()
    page.wait_for_function("document.getElementById('toast').textContent.includes('标记失败')")
    assert editor.input_value()=='Keep these changes if skipping fails.\n\nBest regards,\nIkarao Team' and page.locator('[data-id=case03]').count()==1
    page.evaluate('fixture.failDisposition=false')
    click('case04');ready('case04');hold('/review/threads/case03/prepare-reply')
    click('case03');ready('case03')
    before_count=page.locator('#draft-list .draft').count()
    page.locator('#skip-reply').click();page.get_by_role('button',name='确认不回复',exact=True).click();ready('case04')
    page.wait_for_function("!document.querySelector('[data-id=case03]') && document.querySelector('.undo-disposition')")
    assert page.locator('#draft-list .draft').count()==before_count-1
    editor.fill('Case04 stays open during undo.');release('/review/threads/case03/prepare-reply')
    page.locator('.undo-disposition').click();page.wait_for_selector('[data-id=case03]')
    assert editor.input_value()=='Case04 stays open during undo.\n\nBest regards,\nIkarao Team' and page.locator('#draft-list .draft').count()==before_count
    assert page.evaluate("fixture.calls.filter(c=>c.path.endsWith('/message03/disposition')).at(-1).body").get('revision')==1
    click('case03');ready('case03');page.locator('#skip-reply').click();page.get_by_role('button',name='确认不回复',exact=True).click();ready('case04')
    page.evaluate("changeTab('archive')");page.locator('[data-archive=no_reply]').click();page.wait_for_function("rows.length===1&&rows[0].disposition.active")
    click('case03');page.wait_for_selector('[data-restore-reply]');assert not editor.is_visible()
    page.screenshot(path=str(out/'no-reply-history.png'))
    page.evaluate("""()=>{const v=fixture.inbox[2];v.thread.turns.push({id:'new-case03',sender:v.email,body:'A new customer question.'});
      v.thread.latest_customer_message_id='new-case03'}""")
    page.locator('[data-restore-reply]').click();page.wait_for_function("rows.length===0 && !selected")
    assert page.evaluate("fixture.calls.filter(c=>c.path.endsWith('/message03/disposition')).at(-1).body.action")=='undo'
    page.evaluate("changeTab('drafts')");click('case03');ready('case03')
    assert page.evaluate("selected.latest_customer_message_id")=='new-case03'
    checks.append('Skip failure preserves the editor; success removes exactly one, selects the next and ignores a late draft; toast and history restore by original message ID')
    # The picker has a different data set from the 20 visible thread rows.
    page.evaluate("changeTab('archive')")
    page.locator('#choose-export').click()
    export=page.locator('#picker-export')
    # Stop before Chrome's download manager, which can bypass Playwright routing.
    # test_mail_export_text.py verifies the server-generated file separately.
    page.evaluate("""() => {
      fixture.downloads = [];
      document.addEventListener('click', event => {
        const link=event.target.closest('a[download]');
        if (!link) return;
        event.preventDefault();
        fixture.downloads.push([link.pathname, link.download]);
      }, true);
    }""")
    def exported_selection():
        export.click()
        assert page.evaluate('fixture.downloads.splice(0)')==[
            ['/review/mailbox/export-jobs/synthetic/download','历史邮件-逐封.txt']
        ]
        body=page.evaluate("fixture.calls.filter(c=>c.path==='/review/mailbox/export-jobs').at(-1).body")
        assert body['snapshot']=='demo-snapshot' and body['format']=='txt' and body['mode']=='messages'
        return body['selection']
    first=page.locator('#picker-messages [data-message-id="mail-0"]')
    first.check()
    assert exported_selection()=={'kind':'explicit','message_ids':['mail-0']}
    page.locator('#picker-clear').click()
    assert export.is_disabled()
    page.locator('#picker-all').check()
    assert '51' in export.inner_text()
    page.locator('#picker-next').click()
    last=page.locator('#picker-messages [data-message-id="mail-50"]')
    assert last.is_checked()
    last.uncheck()
    page.locator('#picker-prev').click()
    assert first.is_checked() and '50' in export.inner_text()
    assert exported_selection()=={'kind':'all','excluded_message_ids':['mail-50']}
    page.locator('#close-export-picker').click()
    assert not page.locator('dialog[open]').count()
    checks.append('TXT download uses the selected message or the full snapshot minus cross-page exclusions')
    # Exercise the same queued rewrite and archive navigation used in production.
    page.evaluate("""()=>{const v=fixture.inbox[4];
      fixture.scoreStart=fixture.calls.length;v.body='Here is the original reply for the current question.';
      v.flags={support_plan:{current_emotion:'E2',priority:4}};
      v.rewrite={body:'Here is an updated reply for the current question.',support_plan:{current_emotion:'E1',priority:2}};
      fixture.inbox[5].state='replied';return load()}""")
    click('case05');ready('case05')
    score=page.locator('#details-panel #draft-triage')
    page.locator('#show-details').click()
    assert score.is_visible() and score.inner_text()=='本轮情绪 E2 · 优先级 4/5'
    # Exclude the preceding synthetic export notification from the triage screenshot.
    page.screenshot(path=str(out/'support-current-turn.png'),style='#toast { visibility: hidden }')
    page.locator('#close-details').click()
    open_reply_options(page)
    page.locator('#rewrite').click();page.locator('#rewrite-preview').wait_for()
    assert score.text_content()=='本轮情绪 E2 · 优先级 4/5'
    page.locator('#rewrite-keep').click()
    assert score.text_content()=='本轮情绪 E2 · 优先级 4/5' and 'original reply' in editor.input_value()
    open_reply_options(page)
    page.locator('#rewrite').click();page.locator('#rewrite-apply').click()
    assert score.text_content()=='本轮情绪 E1 · 优先级 2/5'
    assert editor.input_value()=='Here is an updated reply for the current question.'
    editor.fill('A manually updated reply for the current question.')
    page.wait_for_function("selected.body.startsWith('A manually updated reply') && !savePromise")
    assert score.text_content()=='本轮情绪 E1 · 优先级 2/5'
    writes=page.evaluate("fixture.calls.slice(fixture.scoreStart).filter(c=>c.path==='/review/drafts/d-case05'&&c.method==='PUT')")
    assert len(writes)==1 and 'support_plan' not in writes[0]['body'] and writes[0]['body']['body']==editor.input_value()
    assert writes[0]['body']['reviewed_preview_id']=='a'*32
    checks.append('Archive pending draft shows only current scores. Keeping, adopting and saving a queued rewrite respect the reviewed draft')
    page.evaluate("fixture.inbox[4].rewrite={body:'A different reply without a score.'}")
    open_reply_options(page)
    page.locator('#rewrite').click();page.locator('#rewrite-apply').click()
    assert score.count()==0 and page.evaluate("!selected.support_plan")
    page.wait_for_function("fixture.inbox[4].body==='A different reply without a score.'")
    click('case07');ready('case07')
    opener='/review/threads/case05/prepare-reply'
    hold(opener);click('case05');ready('case05')
    page.wait_for_function("selected.savedSnapshot===true")
    assert score.count()==0 and editor.input_value()=='A different reply without a score.'
    release(opener);page.wait_for_function("selected?.thread_id==='case05' && !selected.fromList")
    assert score.count()==0 and not page.evaluate("!!selected.support_plan")
    # Leave details open while a slow read-only history record is loading.
    page.locator('#show-details').click()
    archive='/review/threads/case06'
    hold(archive,'GET');click('case06')
    page.wait_for_function("fixture.waiters.has('GET /review/threads/case06')")
    assert score.count()==0
    release(archive,'GET');page.wait_for_function("selected?.thread_id==='case06'")
    assert score.count()==0
    page.locator('#close-details').click()
    checks.append('Scoreless rewrite, unverified cached draft and slow read-only history never borrow the previous score')
    click('case05');ready('case05');page.wait_for_function("selected?.revision && !selected.fromList")
    job='/review/rewrite-jobs/synthetic'
    page.evaluate("fixture.inbox[4].rewrite={body:'Outdated preview.',support_plan:{current_emotion:'E2',priority:1}}")
    hold(job,'GET')
    open_reply_options(page)
    page.locator('#rewrite').click()
    page.wait_for_function("fixture.waiters.has('GET /review/rewrite-jobs/synthetic')")
    page.evaluate("""()=>{const v=fixture.inbox[4];v.thread.latest_customer_message_id='next-05';
      v.thread.turns.push({id:'next-05',sender:v.email,body:'A different question.'});
      v.body='Reply to a different question.';v.flags={support_plan:{current_emotion:'E3',priority:5}};return load()}""")
    hold(opener);click('case05')
    page.wait_for_function("selected?.latest_customer_message_id==='next-05' && selected.fromList")
    assert score.count()==0
    release(opener);score.wait_for(state='attached');release(job,'GET')
    assert score.text_content()=='本轮情绪 E3 · 优先级 5/5'
    assert editor.input_value()=='Reply to a different question.' and not page.locator('#rewrite-preview').is_visible()
    assert count('/send')==0
    checks.append('Same thread and draft ID with a new customer turn rejects the old rewrite result and cached score')
    # Isolate the attachment scenario from edits saved by the earlier cases.
    page.evaluate("localStorage.clear()")
    page.goto('http://fixture.test/workbench');ready('case01')
    page.evaluate("""()=>{
      const v=fixture.inbox[2],mid=v.thread.latest_customer_message_id;
      v.thread.subject='Display settings';v.thread.turns[0].body='I attached the About screen.';
      v.thread.turns[0].attachments=[{filename:'screen.jpeg',mime_type:'image/jpeg'}];
      v.readings=[{message_id:mid,index:0,filename:'screen.jpeg',status:'read',used_for_draft:false}];
      v.inquiry={latest_message_id:mid,models:['Break X1'],resolution_status:'resolved',sn_color:'黑色'};
      v.body='Please send the serial number.';
      v.profile={summary_scope:'current_inquiry',product_summary:{},product_summary_sources:{}};
      fixture.setLabel=serial=>{
        v.profile={...v.profile,product_summary:{serial_number:serial},product_summary_sources:{serial_number:{
          method:'attachment_ocr',reading_status:'read',reading_reliability:'high_confidence_ocr',
          thread_id:v.thread.thread_id,message_id:mid,attachment:'screen.jpeg'}}}
      };
      return load()
    }""")
    click('case03');ready('case03')
    page.wait_for_function("selected?.id==='d-case03' && document.querySelector('.consultation-chip')?.textContent==='Break X1'")
    assert page.locator('.inbound-reading').inner_text()=='已读取 · 起草时未使用', page.evaluate("({text:document.querySelector('.inbound-reading')?.textContent,readings:selected.attachment_readings,latest:selected.latest_customer_message_id})")
    assert editor.input_value()=='Please send the serial number.'
    serial=page.locator('#customer-profile-view .serial-field dd')
    assert serial.inner_text()=='—'
    profile='/review/threads/case03/customer-profile'
    reads=count(profile)
    page.evaluate("fixture.startLabel=fixture.calls.length;fixture.setLabel('BKX1d90123456')")
    editor.fill('My unsaved response.');page.wait_for_function("document.querySelector('.serial-field dd')?.textContent==='BKX1d90123456'",timeout=4000)
    assert serial.inner_text()=='BKX1d90123456' and editor.input_value()=='My unsaved response.'
    assert page.locator('.inbound-reading').inner_text()=='已读取 · 起草时未使用，SN 已补入资料，请勿重复索取'
    assert page.evaluate("fixture.calls.slice(fixture.startLabel).filter(c=>c.path.includes('/customer-profile')).every(c=>c.method==='GET')") and count(profile)==reads+1
    page.locator('#customer-edit').click()
    assert page.locator('#customer-serial_number').input_value()=='BKX1d90123456'
    assert page.locator('#customer-edit-form input:not([type=checkbox])').count()==5
    page.locator('#customer-edit-cancel').click()
    page.wait_for_function("fixture.inbox[2].body==='My unsaved response.'")
    page.screenshot(path=str(out/'late-about-label.png'))
    checks.append('Read-but-unused photo resolves after an empty first GET on a saved draft, preserving serial case and unsaved reply without regeneration')
    click('case04');ready('case04')
    page.evaluate("fixture.setLabel('BKX1v90123457')")
    hold(profile,'GET');click('case03');ready('case03')
    page.wait_for_function("fixture.waiters.has('GET /review/threads/case03/customer-profile')")
    page.locator('#customer-edit').click();page.locator('#customer-serial_number').fill('My correction')
    release(profile,'GET')
    page.wait_for_function("document.getElementById('customer-error').textContent.includes('当前编辑保留')")
    assert page.locator('#customer-serial_number').input_value()=='My correction'
    page.locator('#customer-edit-cancel').click()
    page.wait_for_function("document.querySelector('.serial-field dd')?.textContent==='BKX1v90123457'")
    assert editor.input_value()=='My unsaved response.'
    assert '请勿重复索取' in page.locator('.inbound-reading').inner_text()
    page.screenshot(path=str(out/'stored-about-label.png'))
    checks.append('Reopening a saved draft while editing a cached label defers the new same-revision serial until cancel and leaves the original draft alone')
    # A preview may be the first time the server has local image bytes.
    page.evaluate("""()=>{
      const v=fixture.inbox[2];v.profile.product_summary={};v.profile.product_summary_sources={};
      v.readings[0].used_for_draft=true;return openRow('case03')
    }""")
    page.wait_for_function("document.querySelector('.serial-field dd')?.textContent==='—'&&document.querySelector('.inbound-reading')?.textContent==='已读取'")
    reads=count(profile)
    editor.fill('Keep my draft during preview.')
    page.wait_for_function("fixture.inbox[2].body==='Keep my draft during preview.'")
    page.evaluate('fixture.previewStart=fixture.calls.length')
    page.evaluate("fixture.setLabel('BKX1z90123458')")
    page.locator('.inbound-file [data-file]').click()
    page.locator('#attachment-close').click()
    page.wait_for_function("document.querySelector('.serial-field dd')?.textContent==='BKX1z90123458'",timeout=2500)
    assert serial.inner_text()=='BKX1z90123458' and count(profile)==reads+1
    assert page.locator('.inbound-reading').inner_text()=='已读取'
    assert editor.input_value()=='Keep my draft during preview.' and count('/send')==0
    assert not page.evaluate("fixture.calls.slice(fixture.previewStart).some(c=>c.path.includes('/rewrite')||c.method==='PUT'||c.path.includes('/retry-attachments'))")
    checks.append('A selected image preview revalidates only the current profile, without rewriting, overwriting, or retrying the attachment')
    # Two different customers, same model and filename. Old-format labels
    # have a padded model code, and the final digit must fit without scrolling.
    page.evaluate('fixture.switchStart=fixture.calls.length')
    long_serial='BKX01'+'9876543000007'
    page.evaluate("""serial=>{
      const v=fixture.inbox[3],mid=v.thread.latest_customer_message_id;
      v.thread.subject='Label photo';v.thread.turns[0].attachments=[{filename:'screen.jpeg',mime_type:'image/jpeg'}];
      v.readings=[{message_id:mid,index:0,filename:'screen.jpeg',status:'read',used_for_draft:false}];
      v.inquiry={latest_message_id:mid,models:['Break X1'],resolution_status:'resolved',sn_color:'黑色'};
      v.body='Stored reply for the label photo.';
      v.profile={summary_scope:'current_inquiry',product_summary:{serial_number:serial},product_summary_sources:{
        serial_number:{thread_id:'case04',message_id:mid,attachment:'screen.jpeg',method:'attachment_ocr',
                       reading_status:'read',reading_reliability:'high_confidence_ocr'}}};
      return load()
    }""",long_serial)
    for width in (1440,1280,900,390):
        page.set_viewport_size({'width':width,'height':900})
        for tid,expected in [('case04',long_serial),('case03','BKX1z90123458')]:
            page.evaluate("id=>openRow(id)",tid);ready(tid)
            page.wait_for_function("n=>document.querySelector('.serial-field dd')?.textContent===n",arg=expected)
            assert serial.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
            assert page.locator('#consultation-models').inner_text()=='Break X1'
            assert '黑色' not in page.locator('#customer-profile-panel').inner_text()
            if tid=='case04':
                assert editor.input_value()=='Stored reply for the label photo.'
                if width==1280:page.screenshot(path=str(out/'long-label-view.png'))
            page.locator('#customer-edit').click()
            field=page.locator('#customer-serial_number')
            assert field.input_value()==expected and field.evaluate('e=>e.scrollWidth<=e.clientWidth+1'),(width,tid)
            assert page.locator('#customer-edit-form input:not([type=checkbox])').count()==5
            if tid=='case04' and width==1280:page.screenshot(path=str(out/'long-label-edit.png'))
            page.locator('#customer-edit-cancel').click()
    assert not page.evaluate("fixture.calls.slice(fixture.switchStart).some(c=>c.method==='PUT'||c.path.endsWith('/send')||c.path.includes('/rewrite'))")
    checks.append('Padded 18-character label and mixed-case About serial stay distinct and fully visible in view/edit at 1440, 1280, 900 and 390')
    assert not errors,errors
    # Keep the artifact useful on opening without a hash.
    path.write_text(html.replace("location.hash==='#attachments'","!location.hash||location.hash==='#attachments'"))
(out/'check-results.json').write_text(json.dumps({'checks':checks,'elapsed_seconds':timings,'errors':errors},indent=2))
print(json.dumps({'checks':checks,'elapsed_seconds':timings},ensure_ascii=False))
