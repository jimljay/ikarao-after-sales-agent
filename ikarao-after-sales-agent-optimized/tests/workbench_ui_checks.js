// Synthetic DOM behavior checks only. No browser, Gmail, model, or real sends.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '../app/static/workbench.html'), 'utf8');
const script = html.match(/<script[^>]*>([\s\S]*?)<\/script>/)[1].replace(/\ninit\(\);/, '\n');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) {
    const classes = new Set();
    elements.set(id, {id, value:'', innerHTML:'', textContent:'', disabled:false, checked:false, open:false,
      selectedOptions:[{textContent:'跟随客户语言'}],
      classList:{add(...c){c.forEach(v=>classes.add(v))},remove(...c){c.forEach(v=>classes.delete(v))},
        toggle(c,on){const value=on??!classes.has(c);if(value)classes.add(c);else classes.delete(c)},contains(c){return classes.has(c)}},
      querySelector(selector){return element(id+selector)},showModal(){this.open=true},close(){this.open=false}});
  }
  return elements.get(id);
}
const calls = [];
const context = vm.createContext({
  console, URLSearchParams, AbortController,
  document:{getElementById:element,querySelector:element,querySelectorAll:()=>[]},
  window:{addEventListener(){}}, location:{search:'',hash:'',pathname:'/workbench'}, history:{replaceState(){}},
  setTimeout:()=>1, clearTimeout(){}, confirm:()=>true,
  fetch: async (url, options)=>{
    calls.push({url,method:options.method,body:JSON.parse(options.body||'{}')});
    return {ok:true,json:async()=>({body:'Guten Tag, hier ist eine neue Antwort.',saved:false,internal_summary:'合成测试'})};
  }
});
vm.runInContext(script, context);
function run(code){return vm.runInContext(code,context)}
run(`status={mailbox:'support@example.com',send_enabled:true,model_provider:'fake',model_host:'fake.example'};
showDraft({id:'r1',thread_id:'t1',subject:'Re: Question',to:'customer@example.com',body:'Reply only.\\n\\nOn Tuesday, Alex wrote:\\n> Old quote',reply_body:'Reply only.',quoted_body:'\\n\\nOn Tuesday, Alex wrote:\\n> Old quote',revision:'${'a'.repeat(64)}',thread_revision:'${'b'.repeat(64)}',turns:[{sender:'customer@example.com',body:'Question\\n\\n> Old quote',display_body:'Question',quoted_body:'\\n\\n> Old quote'}]});`);
assert.equal(element('editor').value, 'Reply only.');
assert.equal(run('dirty()'), false);
assert.equal(element('draft-quote').open, false);
assert.ok(element('thread-messages').innerHTML.includes('<details class="mail-quote">'));
run(`showThread({turns:[{display_body:'<img src=x onerror=alert(1)>',quoted_body:'<script>alert(2)</script>'}]})`);
assert.ok(element('thread-messages').innerHTML.includes('&lt;img'));
assert.ok(element('thread-messages').innerHTML.includes('&lt;script&gt;'));
assert.equal(element('thread-messages').innerHTML.includes('<img'),false);
assert.equal(element('thread-messages').innerHTML.includes('<script>'),false);
element('reply-language').value = 'auto';
element('rewrite').onclick();
assert.equal(element('confirmation').open, true);
assert.equal(element('final-send').textContent, '确认重新起草');
assert.equal(element('final-send').disabled, true);
assert.equal(element('confirm-body').textContent, 'Question');
assert.equal(element('confirm-context').open, false);
element('approved').checked = true;
element('approved').onchange();
assert.equal(element('final-send').disabled, false);
(async()=>{
  await element('final-send').onclick();
  assert.equal(calls.length,1);
  assert.ok(calls[0].url.endsWith('/rewrite'));
  assert.equal(calls[0].body.confirmed,true);
  assert.equal(element('editor').value,'Guten Tag, hier ist eine neue Antwort.');
  assert.equal(run('dirty()'),true);
  assert.ok(run('selected.body').includes('Old quote'));
  assert.equal(element('confirmation').open,false);
  assert.equal(calls.some(c=>c.url.endsWith('/send')||c.method==='PUT'),false);
  console.log('Workbench UI behavior checks passed: compact editor, folded quotes, consent button, rewrite preview without send.');
})().catch(error=>{console.error(error);process.exitCode=1});
