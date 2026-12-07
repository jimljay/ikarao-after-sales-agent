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
      selectedOptions:[{textContent:'跟随客户语言'}], style:{setProperty(){}}, dataset:{}, listeners:{}, addEventListener(event,fn){this.listeners[event]=fn}, setAttribute(){}, appendChild(){},
      classList:{add(...c){c.forEach(v=>classes.add(v))},remove(...c){c.forEach(v=>classes.delete(v))},
        toggle(c,on){const value=on??!classes.has(c);if(value)classes.add(c);else classes.delete(c)},contains(c){return classes.has(c)}},
      querySelector(selector){return element(id+selector)},showModal(){this.open=true},close(){this.open=false}});
  }
  return elements.get(id);
}
const filters=['all','ready','attention'].map(filter=>{
  const button=element('filter-'+filter);button.dataset.filter=filter;return button;
});
const calls = [];
const context = vm.createContext({
  console, URLSearchParams, AbortController,
  document:{getElementById:element,querySelector:element,querySelectorAll:selector=>selector==='[data-filter]'?filters:[],createElement:element},
  window:{addEventListener(){}}, location:{search:'',hash:'',pathname:'/workbench'}, history:{replaceState(){}},
  setTimeout:(callback,ms)=>{if(ms===0)setImmediate(callback);return 1}, clearTimeout(){}, setInterval:()=>1, clearInterval(){}, confirm:()=>true,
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
(async()=>{await element('rewrite').onclick();
assert.equal(element('confirmation').open, true);
assert.equal(element('final-send').textContent, '确认重新起草');
assert.equal(element('final-send').disabled, true);
assert.equal(element('confirm-body').textContent, 'Question');
assert.equal(element('confirm-context').open, false);
element('approved').checked = true;
element('approved').onchange();
assert.equal(element('final-send').disabled, false);
  await element('final-send').onclick();
  assert.equal(calls.length,1);
  assert.ok(calls[0].url.endsWith('/rewrite'));
  assert.equal(calls[0].body.confirmed,true);
  assert.equal(element('editor').value,'Guten Tag, hier ist eine neue Antwort.');
  assert.equal(run('dirty()'),true);
  assert.ok(run('selected.body').includes('Old quote'));
  assert.equal(element('confirmation').open,false);
  assert.equal(calls.some(c=>c.url.endsWith('/send')||c.method==='PUT'),false);

  // Typing never writes; one explicit save captures only the clicked version.
  const waiters=[];
  context.fetch=async(url,options)=>{const body=JSON.parse(options.body||'{}');calls.push({url,method:options.method,body});return await new Promise(resolve=>waiters.push(()=>resolve({ok:true,json:async()=>({id:'r1',thread_id:'t1',subject:'Re: Question',to:'customer@example.com',body:body.body,reply_body:body.body,revision:'c'.repeat(64),thread_revision:'b'.repeat(64),turns:[]})})));};
  const beforeTyping=calls.length;
  element('editor').value='First edit';element('editor').oninput();
  assert.equal(calls.length,beforeTyping);
  assert.equal(element('send').disabled,false);
  const saving=run('save()');await new Promise(resolve=>setImmediate(resolve));
  assert.equal(waiters.length,1);
  element('editor').value='Newer edit while saving';element('editor').oninput();
  waiters.shift()();assert.equal(await saving,true);
  assert.equal(element('editor').value,'Newer edit while saving');
  assert.equal(waiters.length,0);assert.equal(run('dirty()'),true);
  assert.equal(run('selected.reply_body'),'First edit');
  assert.equal(run('savePromise'),null);
  // Background refresh never touches dirty text or initiates model work.
  const beforeRefresh=calls.length;await run('refreshBackground()');
  assert.equal(calls.length,beforeRefresh);
  // A failed explicit save keeps local edits while staying on this email.
  context.fetch=async()=>({ok:false,status:409,json:async()=>({detail:'Another staff member edited this draft'})});
  assert.equal(await run('save()'),false);
  assert.equal(element('editor').value,'Newer edit while saving');
  assert.ok(element('save-state').classList.contains('error'));
  // Switching discards unsaved edits without save requests or a popup.
  context.confirm=()=>{throw Error('No discard confirmation is allowed')};
  const beforeLeave=calls.length;
  assert.equal(await run('cleanToLeave()'),true);
  assert.equal(element('editor').value,'First edit');
  assert.equal(calls.length,beforeLeave);
  // Selecting a pending thread automatically opens its prepared draft.
  context.fetch=async(url,options)=>{calls.push({url,method:options.method});return {ok:true,json:async()=>({status:'ready',draft:{id:'r2',thread_id:'t2',revision:'d'.repeat(64),thread_revision:'e'.repeat(64),body:'Hi, here is your prepared reply.',turns:[]}})}};
  await run("openRow('t2')");
  assert.ok(calls.at(-1).url.endsWith('/threads/t2/prepare-reply'));
  assert.equal(calls.at(-1).method,'POST');
  assert.equal(element('editor').value,'Hi, here is your prepared reply.');
  assert.equal(element('confirmation').open,false);
  context.fetch=async(url,options)=>{calls.push({url,method:options.method});return {ok:true,json:async()=>({threads:[],next_page_token:''})}};
  run("selected=null;tab='mail';busy=false");await run('load()');
  assert.ok(calls.at(-1).url.startsWith('/review/mailbox?state=replied'));
  // Archive continues automatically. The pending inbox exposes its own cursor.
  const archiveStart=calls.length;let pages=0;
  context.fetch=async(url,options)=>{calls.push({url,method:options.method});if(url.startsWith('/review/mailbox/export-count?'))return {ok:true,json:async()=>({status:'ready',messages:8,threads:3})};const page=pages++;return {ok:true,json:async()=>({threads:[{id:'auto-'+page,thread_id:'auto-'+page,customer:'Customer',subject:'Question'}],next_page_token:page<2?String(page+1):'',total:3,sync:{phase:'incremental'}})}};
  run("tab='archive';selected=null");await run('load()');
  for(let i=0;i<8;i++)await new Promise(resolve=>setImmediate(resolve));
  assert.equal(run('rows.length'),3);assert.equal(pages,3);assert.equal(run('next'),'');
  assert.equal(element('history-export-count').textContent,'可导出 8 封邮件');
  assert.ok(calls.slice(-3).every(c=>c.method==='GET'));
  const archivePages=calls.slice(archiveStart).filter(c=>c.url.startsWith('/review/mailbox?'));
  assert.equal(archivePages.length,3);
  for(const call of archivePages){
    const params=new URL(call.url,'https://fixture.test').searchParams;
    assert.equal(params.get('scope'),'archive');
    assert.equal(params.has('draft_filter'),false);
  }
  let fail=true;
  context.fetch=async(url,options)=>{
    calls.push({url,method:options.method});
    assert.ok(url.includes('scope=recent&draft_filter=all'));
    const later=url.includes('page_token=20%3Ab');
    if(later&&fail){fail=false;throw Error('offline')}
    return {ok:true,json:async()=>({threads:later?[{id:'b'},{id:'c'}]:[{id:'a'},{id:'b'}],
      total:3,next_page_token:later?'':'20:b',sync:{phase:'incremental'}})};
  };
  run("tab='drafts';filter='all';selected=null;busy=false");await run('load()');
  assert.equal(element('load-more').classList.contains('hidden'),false);
  assert.equal(element('list-state').textContent,'2 / 3 个对话');
  await element('load-more').onclick();
  assert.equal(element('load-more').textContent,'重试');
  assert.equal(run('rows.length'),2);
  await element('load-more').onclick();
  assert.equal(run("rows.map(r=>r.id).join(',')"),'a,b,c');
  assert.equal(element('load-more').classList.contains('hidden'),true);
  assert.ok(calls.slice(-3).every(c=>c.method==='GET'));
  // A pending search must never count the historical archive, even on scroll,
  // retry or background refresh. Historical backfill does not make recent data partial.
  const inbox=Array.from({length:120},(_,i)=>({id:'recent-'+i,has_agent_draft:i<115}));
  const list=element('draft-list'),search=element('search'),requests=[];
  const settle=async()=>{for(let i=0;i<4;i++)await new Promise(resolve=>setImmediate(resolve))};
  context.fetch=async(url,options)=>{
    const p=new URL(url,'https://fixture.test').searchParams;
    requests.push({method:options.method,...Object.fromEntries(p)});
    const filtered=inbox.filter(r=>p.get('draft_filter')==='all'||r.has_agent_draft===(p.get('draft_filter')==='ready'));
    const offset=p.has('page_token')?100:0;
    return {ok:true,json:async()=>({threads:filtered.slice(offset,offset+100),total:filtered.length,
      next_page_token:filtered.length>offset+100?'123:row+100':'',
      sync:{phase:'incremental',older_archive:'in_progress',total_threads:3851}})};
  };
  search.value='sample + order & 5';
  for(const button of filters){
    const group=button.dataset.filter,start=requests.length;
    button.onclick();await settle();
    const total={all:120,ready:115,attention:5}[group];
    assert.equal(run('mailboxTotal'),total);
    assert.equal((list.innerHTML.match(/data-id="/g)||[]).length,Math.min(100,total));
    if(total>100){
      assert.equal(element('list-state').textContent,'100 / '+total+' 个对话');
      Object.assign(list,{scrollTop:11500,scrollHeight:11800,clientHeight:600});
      list.listeners.scroll();await settle();
      assert.equal(requests.at(-1).page_token,'123:row+100');
      assert.equal(run('rows.length'),total);
      list.scrollTop=0;
    }
    assert.equal(element('load-more').classList.contains('hidden'),true);
    assert.equal(element('list-state').textContent,'共 '+total+' 个对话');
    assert.equal((list.innerHTML.match(/data-id="/g)||[]).length,total);
    search.oninput();search.onkeydown({key:'Enter'});await settle();
    assert.equal(requests.at(-1).page_token,undefined);
    await run('load(false,true,true)');
    assert.equal(requests.at(-1).refresh,'true');
    for(const request of requests.slice(start)){
      assert.equal(request.method,'GET');assert.equal(request.state,'pending');
      assert.equal(request.scope,'recent');assert.equal(request.draft_filter,group);
      assert.equal(request.q,search.value);
    }
  }
  run("mailSync={phase:'incremental',older_archive:'awaiting_server_configuration'};showListProgress(mailboxTotal)");
  assert.equal(element('list-state').textContent,'共 5 个对话');
  run("mailSync.phase='recent';showListProgress(mailboxTotal)");
  assert.match(element('list-state').textContent,/仅已同步/);
  run("mailSync.error='gmail_rate_limited';showListProgress(mailboxTotal)");
  assert.match(element('list-state').textContent,/同步异常/);
  assert.ok(html.includes('.nav:hover'));
  assert.ok(html.includes('aria-label="保存草稿"'));
  assert.equal(html.includes('data-tab="history"'),false);
  // Curation is an explicit administrator action and never a mail operation.
  run("status.user={role:'admin'};fillLearning();");
  element('case-title').value='Microphone charging';
  element('case-problem').value='Microphone will not charge';
  element('case-answer').value='Ask for the indicator status.';
  element('case-conditions').value='After the slot swap test.';
  let caseWrites=0;
  context.fetch=async(url,options)=>{
    if(options.method==='POST'||options.method==='PUT'){
      caseWrites++;const payload=JSON.parse(options.body);assert.equal(payload.confirmed,true);
      assert.ok(url.startsWith('/review/learning-cases'));
      return {ok:true,json:async()=>({...payload,id:'case1',revision:caseWrites})};
    }
    return {ok:true,json:async()=>({records:[{id:'case1',title:'<img src=x>',active:true,revision:1}],total:1,next_offset:null,storage_bytes:32768,storage_limit_bytes:134217728,enabled:true})};
  };
  await element('learning-form').onsubmit({preventDefault(){}});
  assert.equal(caseWrites,0);
  element('case-confirmed').checked=true;
  await element('learning-form').onsubmit({preventDefault(){}});
  assert.equal(caseWrites,1);
  assert.equal(run('learningDirty()'),false);
  assert.equal(element('case-confirmed').checked,false);
  assert.ok(element('learning-list').innerHTML.includes('&lt;img'));
  assert.equal(element('learning-list').innerHTML.includes('<img'),false);
  assert.equal(run('learningEditing.revision'),1);
  element('case-active').checked=false;element('case-confirmed').checked=true;
  await element('learning-form').onsubmit({preventDefault(){}});
  assert.equal(caseWrites,2);
  assert.equal(run('learningEditing.active'),false);
  console.log('Workbench UI checks passed: escaped mail, folded quotes, manual save, discard on switch, automatic selected-thread preparation, send consent.');
})().catch(error=>{console.error(error);process.exitCode=1});
