"""Offline learning controls. Only synthetic sent-event identifiers are used."""
from pathlib import Path


def exercise_learning(page, passed, shot):
    page.set_viewport_size({'width':1440,'height':980})
    page.goto('http://fixture.test/workbench')
    page.wait_for_function("selected?.thread_id==='alpha'")
    page.evaluate(Path(__file__).with_name('learning_ui_fixture.js').read_text())
    loc=page.locator
    def click(selector):
        loc(selector).click(timeout=5000)
    def loaded():
        loc('.learn-stats').wait_for(timeout=5000)
    def actions(action):
        return loc('[data-review-action='+action+']')
    loc('#editor').fill('Keep this unsaved reply while evaluating previous mail.')
    click('#open-settings');click('#to-learning');loaded()
    assert '50%' in loc('#learn-overview').inner_text()
    assert '有可避免的追问' in loc('#learn-records').inner_text()
    assert '版本对比' in loc('#learn-overview').inner_text()
    assert actions('approve').count()==1 and actions('reject').count()==2
    assert not loc('#learn-records img').count()
    page.evaluate("fixture.cases[1].guidance='先核实处理结果，再记录客户是否已解决问题。'")
    click('#learn-refresh');loaded()
    shot('learning-center.png')
    actions('approve').click()
    page.wait_for_function("fixture.cases[0].status==='approved'")
    loc('#learn-filter').select_option('approved')
    assert actions('revoke').count()==1
    actions('revoke').click()
    page.wait_for_function("fixture.cases[0].status==='revoked'")
    loc('#learn-filter').select_option('pending')
    actions('reject').click()
    assert page.evaluate("fixture.reviews")==[{'action':'approve','revision':1},{'action':'revoke','revision':2},{'action':'reject','revision':1}]
    passed('Only eligible records can be adopted. Approval, withdrawal and rejection use the displayed revision')
    page.evaluate("fixtureSetRole('staff');fixture.scopeDenied=true")
    click('#learn-refresh');page.wait_for_function("document.querySelector('#learn-message').textContent.includes('无权')")
    assert not loc('.learn-row').count()
    page.evaluate("fixture.scopeDenied=false;fixture.unavailable=true")
    click('#learn-refresh');page.wait_for_function("document.querySelector('#learn-message').textContent.includes('暂不可用')")
    page.evaluate("fixture.unavailable=false;fixture.noCases=true")
    click('#learn-refresh');loaded()
    assert '暂无评价' in loc('#learn-overview').inner_text() and '0%' not in loc('#learn-overview').inner_text()
    page.evaluate("fixture.noCases=false;fixture.cases[0].status='pending'")
    click('#learn-refresh');loaded()
    assert loc('.learn-row').count()==1 and not loc('[data-review-action]').count()
    page.set_viewport_size({'width':390,'height':844})
    assert loc('#learning-center').evaluate('e=>e.scrollWidth<=e.clientWidth')
    shot('learning-mobile.png')
    page.set_viewport_size({'width':1440,'height':980})
    click('#settings-back');click('#settings-close')
    assert loc('#editor').input_value()=='Keep this unsaved reply while evaluating previous mail.'
    passed('Staff cannot review. Denied, unavailable and empty data stay distinct. Narrow settings retain the draft')
    click('#show-details');click('[data-evaluate]')
    loc('#feedback-critical').select_option('false')
    loc('#feedback-outcome').select_option('resolved')
    loc('#metric-rounds').select_option('false')
    shot('learning-feedback.png')
    page.evaluate("""()=>{fixture.feedbackHold=fixture.hold('/review/learning/feedback','POST');
      const b=document.querySelector('#feedback-save');b.click();b.click()}""")
    page.wait_for_function('fixture.waiters.has(fixture.feedbackHold)')
    assert page.evaluate('fixture.feedbackWrites.length')==1
    page.evaluate('fixture.release(fixture.feedbackHold)')
    page.wait_for_function("document.querySelector('#feedback-message').textContent.includes('已保存')")
    assert loc('#feedback-save').is_disabled()
    click('#feedback-close');click('[data-evaluate]')
    assert loc('#feedback-save').is_disabled() and loc('#metric-rounds').input_value()=='false'
    loc('#feedback-outcome').select_option('partial');click('#feedback-save')
    writes=page.evaluate('fixture.feedbackWrites')
    assert len(writes)==2 and writes[1]['revision']==1 and writes[1]['draft_id']=='sent-alpha'
    assert set(writes[0])=={'thread_id','draft_id','goal','metrics','outcome','critical_error'}
    assert writes[0]['metrics']['rounds'] is False and writes[0]['metrics']['intent'] is None
    loc('#feedback-goal').fill('2');loc('#feedback-goal').press('Tab')
    assert loc('#feedback-outcome').input_value()=='unknown' and loc('#feedback-critical').input_value()==''
    loc('#feedback-critical').select_option('false');click('#feedback-save')
    assert page.evaluate("fixture.feedbackWrites.at(-1).goal===2&&!('revision' in fixture.feedbackWrites.at(-1))")
    loc('#feedback-goal').fill('1');loc('#feedback-goal').press('Tab')
    assert loc('#feedback-outcome').input_value()=='partial' and loc('#feedback-save').is_disabled()
    click('#feedback-close')
    passed('Sent-event feedback is optional, structured, deduplicated on double-click and unchanged reopen, revision-bound on update')
    page.evaluate("fixture.slow=fixture.hold('/review/learning/cases')")
    click('[data-evaluate]');page.wait_for_function('fixture.waiters.has(fixture.slow)')
    assert loc('#feedback-save').is_disabled() and loc('#feedback-outcome').input_value()=='unknown'
    assert loc('#feedback-critical').input_value()=='' and loc('#metric-rounds').input_value()==''
    page.evaluate("openRow('beta')")
    assert not loc('#reply-feedback').is_visible() and not loc('[data-evaluate]').count()
    page.evaluate("fixture.release(fixture.slow)")
    click('#show-details');click('[data-evaluate]')
    assert loc('#feedback-outcome').input_value()=='unknown' and loc('#feedback-critical').input_value()==''
    assert 'alpha' not in loc('#reply-feedback').inner_text()
    click('#feedback-close');click('#close-details')
    assert not page.evaluate("fixture.calls.some(c=>c.path.endsWith('/send')||c.path.endsWith('/prepare-send'))")
    passed('Slow evaluations are scoped to the original sent draft and cannot follow a thread switch')
