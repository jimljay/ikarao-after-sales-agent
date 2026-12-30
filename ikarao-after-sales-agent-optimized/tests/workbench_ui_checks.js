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
    const classes = new Set(), attributes = new Map();
    elements.set(id, {id, value:'', innerHTML:'', textContent:'', disabled:false, checked:false, open:false,
      selectedOptions:[{textContent:'跟随客户语言'}], style:{setProperty(){}}, dataset:{}, listeners:{}, addEventListener(event,fn){this.listeners[event]=fn}, appendChild(){}, remove(){},
      setAttribute(k,v){attributes.set(k,String(v))},getAttribute(k){return attributes.get(k)??null},removeAttribute(k){attributes.delete(k)},
      classList:{add(...c){c.forEach(v=>classes.add(v))},remove(...c){c.forEach(v=>classes.delete(v))},
        toggle(c,on){const value=on??!classes.has(c);if(value)classes.add(c);else classes.delete(c)},contains(c){return classes.has(c)}},
      querySelector(selector){return selector==='svg'&&!this.innerHTML.includes('<svg')?null:element(id+selector)},showModal(){this.open=true},close(){this.open=false}});
  }
  return elements.get(id);
}
// Seed the actual controls. Assigning textContent to an icon button destroys its SVG.
for(const id of ['save','send']){
  const [,attrs,contents]=html.match(new RegExp('<button([^>]*id="'+id+'"[^>]*)>([\\s\\S]*?)</button>'));
  const button=element(id);
  button.classList.add(...attrs.match(/class="([^"]+)"/)[1].split(/\s+/));
  button.innerHTML=contents;
  Object.defineProperty(button,'textContent',{
    get(){return this.innerHTML.replace(/<[^>]+>/g,'')},set(text){this.innerHTML=text}
  });
}
for(const id of ['global-loading-bar','view-loading-bar','error-banner']){
  assert.match(html,new RegExp('<div id="'+id+'" class="[^"]*\\bhidden\\b'));
  element(id).classList.add('hidden');
}
const filters=['all','ready','attention'].map(filter=>{
  const button=element('filter-'+filter);button.dataset.filter=filter;return button;
});
const calls = [];
const context = vm.createContext({
  console, URLSearchParams, AbortController, navigator:{},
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
async function checkThreadSummary(){
  // The card gets fresh DOM nodes. Fail the test on any HTML sink in its subtree.
  function node(tag){
    const attrs=new Map();
    return {tag,children:[],className:'',text:'',
      set innerHTML(value){if(tag!=='details')assert.fail('HTML sink in summary');this.markup=value},
      get textContent(){return this.text+this.children.map(child=>child.textContent).join('')},
      set textContent(value){this.text=value;this.children=[]},
      get childElementCount(){return this.children.length},
      querySelectorAll(){return []},append(...children){this.children.push(...children)},
      replaceChildren(...children){this.children=children;this.text=''},
      setAttribute(key,value){attrs.set(key,value)},getAttribute(key){return attrs.get(key)},
      querySelector(tag){return this.children.find(c=>c.tag===tag)||this.children.map(c=>c.querySelector(tag)).find(Boolean)},
      remove(){if(panel.card===this)panel.card=null},focus(){}};
  }
  const panel=element('thread-messages'),requests=[],timers=new Map();
  panel.parentElement={scrollTop:0};
  panel.prepend=card=>{assert.match(panel.innerHTML,/^<article class="message">/);panel.card=card};
  context.document.createElement=node;
  context.fetch=(url,options)=>new Promise(resolve=>requests.push({url,options,resolve}));
  context.setTimeout=(fn,ms)=>{timers.set(fn,ms);return fn};
  context.clearTimeout=fn=>timers.delete(fn);
  run(`status.user={id:'reader'};inbox={id:'box',email:'support@example.test',revision:2,enabled:true,available:true};
       mailboxDirectory={mailboxes:[inbox]};pendingOriginal=null;tab='drafts';`);
  const attack='<img src=x onerror=alert(1)>';
  const ready={eligible:true,source_revision:'rev1',turn_count:3,customer_turns:2,support_turns:1,
    status:'ready',truncated:true,mailbox_id:'box',thread_id:'test',mode:'thread_summary',
    summary:{status_summary:attack,timeline:[{role:'customer',date:'12/27',summary:'无法开机'},
      {role:'support',date:'12/28',summary:'要求提供 SN'}],collected:['SN 123'],
      commitments:['核验后答复'],missing_items:['视频'],open_questions:['如何退回'],deadline:'12/31'}};
  panel.childNodes=[];
  panel.append=(...items)=>panel.history.push(...items);
  function paint(info,thread='test',history_view){
    panel.history=[];
    context.fixture={thread_id:thread,mailbox_id:run('inbox.id'),subject:'Question',thread_reading:info,history_view,
      turns:[{id:'m1',body:'Help'},{id:'m2',is_support:true,body:'Checking'},{id:'m3',body:'Still broken'}]};
    run('selected=fixture;showThread(fixture)');
    assert.doesNotMatch(panel.innerHTML,/cn-entry|cn-panel|本封摘要|全文翻译/);
  }
  const action=()=>panel.card.querySelector('button');
  const text=()=>panel.card.textContent;
  assert.doesNotMatch(script,/cn-entry|cn-panel|chinese-reading\?mode=/);
  const fallback={mode:'with_summary',items:[{date:'12/26',quotes:[{kind:'原文',text:'earlier'}],attachments:[]}]};
  for(const status of ['missing','pending','failed','unavailable']){
    paint({eligible:true,source_revision:status,status},'test',fallback);
    assert.ok(panel.history[0].textContent.includes('earlier'),status);
  }
  panel.parentElement.scrollTop=41;
  paint({...ready,source_revision:'scrolled'},'test',fallback);
  assert.equal(panel.history.length,0);
  assert.equal(text(),'全线程摘要已就绪 · 点击展开');
  action().onclick();assert.ok(text().includes('当前进度'));
  panel.parentElement.scrollTop=40;
  paint(ready);
  assert.equal(requests.length,0);
  assert.equal(panel.card.className,'thread-summary-card');
  assert.equal(panel.card.querySelector('ol').getAttribute('aria-label'),'沟通时间线');
  for(const expected of ['全线程摘要','已沟通 3 封（客 2 · 服 1）','部分覆盖','截止期：12/31',
      '当前进度',attack,'12/27 客户','12/28 客服','已收集 / 客服已承诺','待补充 / 本轮必答',
      '✓ SN 123','✓ 客服承诺：核验后答复','! 视频','? 如何退回','⏰ 12/31'])assert.ok(text().includes(expected),expected);
  assert.equal(panel.card.querySelector('img'),undefined);
  action().onclick();paint(ready);
  assert.equal(action().getAttribute('aria-expanded'),'false');
  assert.ok(!text().includes('当前进度'));
  action().onclick();
  assert.equal(action().getAttribute('aria-expanded'),'true');
  assert.ok(text().includes('当前进度'));
  paint({...ready,source_revision:'single',turn_count:1,truncated:false,
    summary:{...ready.summary,commitments:[],collected:[],missing_items:[],open_questions:[],deadline:''}});
  assert.match(text(),/来信摘要/);assert.doesNotMatch(text(),/已沟通|已收集|待补充|截止期/);
  paint({...ready,source_revision:'stale',status:'failed',summary:undefined,
    previous_summary:ready.summary,previous_turn_count:2,previous_saved_at:1798601000});
  assert.equal(requests.length,0);
  assert.match(text(),/上次已保存摘要（可能已过时） · 2 封/);
  assert.ok(text().includes(attack));
  assert.equal(action().textContent,'重试');
  const missing={eligible:true,source_revision:'rev1',status:'missing'};
  paint(missing);
  assert.equal(requests.length,0);
  assert.equal(action().textContent,'生成摘要');
  const first=action().onclick();
  action().onclick();
  assert.equal(requests.length,1);
  const post=requests.shift();
  assert.equal(post.url,'/review/threads/test/thread-summary');
  assert.equal(post.options.method,'POST');
  assert.equal(post.options.headers['X-Workbench-Actor'],'reader');
  assert.equal(post.options.headers['X-Mailbox-Id'],'box');
  assert.equal(post.options.headers['X-Mailbox-Revision'],'2');
  assert.ok(panel.innerHTML.includes('Still broken'));
  post.resolve(response({...ready,status:'pending'}));await first;
  assert.match(text(),/全线程摘要准备中…查看进度/);
  assert.equal(timers.size,1);
  const poll=[...timers.keys()][0](),get=requests.shift();
  assert.equal(get.options.method,'GET');
  panel.parentElement.scrollTop=41;
  get.resolve(response(ready));await poll;
  assert.equal(text(),'全线程摘要已就绪 · 点击展开');
  assert.equal(panel.parentElement.scrollTop,41);
  action().onclick();assert.ok(text().includes('当前进度'));
  panel.parentElement.scrollTop=0;
  paint({...missing,status:'failed',source_revision:'retry'});
  assert.equal(action().textContent,'重试');
  const retry=action().onclick(),stale=requests.shift();
  assert.equal(stale.options.method,'POST');
  stale.resolve(response(ready));await retry;
  assert.match(text(),/原文已变化/);
  paint({...missing,status:'pending'});
  const old=action().onclick(),late=requests.shift();
  paint(missing,'other');
  assert.equal(late.options.signal.aborted,true);
  late.resolve(response(ready));await old;
  assert.equal(action().textContent,'生成摘要');
  paint(missing);
  const wrongBox=action().onclick(),wrong=requests.shift();
  wrong.resolve(response({...ready,mailbox_id:'second'}));await wrongBox;
  assert.match(text(),/原文已变化/);assert.ok(!text().includes(attack));
  paint({...missing,status:'pending',source_revision:'switch'});
  const switching=action().onclick(),previous=requests.shift();
  run("inbox={...inbox,id:'second',email:'second@example.test'};mailboxDirectory.mailboxes.push(inbox);++inboxEpoch");
  paint({...missing,source_revision:'switch'});
  assert.equal(previous.options.signal.aborted,true);
  previous.resolve(response({...ready,source_revision:'switch'}));await switching;
  assert.equal(action().textContent,'生成摘要');
  assert.ok(!text().includes(attack));
  const leaving=action().onclick(),away=requests.shift();
  run('clearPhoneContent=()=>{};stopIgMedia=()=>{};cleanToLeave=async()=>true;busy=false');
  await run("changeTab('online-chat')");
  assert.equal(away.options.signal.aborted,true);
  away.resolve(response(ready));await leaving;
  assert.equal(panel.card,null);
  assert.equal(timers.size,0);
}
const hidden=id=>element(id).classList.contains('hidden');
const clockTime=/^(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d$/;
function checkButton(id,loading,label){
  const button=element(id);
  assert.equal(button.classList.contains('is-loading'),loading,id);
  assert.equal(button.getAttribute('aria-busy'),loading?'true':null,id);
  assert.equal(button.textContent,label,id);
  assert.ok(button.classList.contains('button'));
  assert.ok(button.classList.contains(id==='save'?'icon-save':'primary'));
}
function checkViewLoading(){
  // Drive the actual timer callbacks without wall-clock sleeps or scheduler jitter.
  const {setTimeout,clearTimeout}=context,timers=new Map();
  let now=0;
  context.setTimeout=(fn,delay)=>{timers.set(fn,now+delay);return fn};
  context.clearTimeout=fn=>timers.delete(fn);
  function advance(ms){
    now+=ms;
    for(const [fn,due] of timers)if(due<=now){timers.delete(fn);fn()}
  }
  const show=run('showViewLoading'),hide=run('hideViewLoading');
  try{
    const quick=show('快');
    assert.ok(hidden('view-loading-bar'));
    advance(149);assert.ok(hidden('view-loading-bar'));
    hide(quick);advance(1);assert.ok(hidden('view-loading-bar'));
    const slow=show('正在加载列表…');
    advance(149);assert.ok(hidden('view-loading-bar'));
    advance(1);assert.equal(hidden('view-loading-bar'),false);
    assert.equal(element('view-loading-text').textContent,'正在加载列表…');
    const newer=show('正在读取邮件内容…');
    advance(150);hide(slow);
    assert.equal(hidden('view-loading-bar'),false);
    assert.equal(element('view-loading-text').textContent,'正在读取邮件内容…');
    hide(newer);assert.ok(hidden('view-loading-bar'));
  }finally{Object.assign(context,{setTimeout,clearTimeout})}
}
function holdFetch(){
  const pending=[];
  context.fetch=(url,{method})=>new Promise((resolve,reject)=>pending.push({url,method,resolve,reject}));
  return pending;
}
const response=(data,status=200,headers={})=>new Response(JSON.stringify(data),{status,headers});
async function checkUnifiedRecovery(){
  // The basic editor checks run without optional features. Install the actual
  // feature script here to exercise its status strip and button handlers.
  run(fs.readFileSync(path.join(__dirname,'../app/static/workbench_features.js'),'utf8'));
  const boxes=['primary','secondary'].map(id=>({id,email:id+'@example.test',channel:id,revision:1,enabled:true,available:true}));
  context.boxes=boxes;
  const healthy={sync_enabled:true,last_success:1700000000,can_retry:false};
  context.healthy=healthy;
  run(`status.user.id="operator-a";mailboxDirectory={unified_inbox:true,mailboxes:boxes};inbox=boxes[0];automation={health:healthy};
       rows=[];tab='drafts';selected=null;busy=false;navigating=false;healthReadFailed=false`);
  element('draft-list').scrollTop=0;
  const requests=[];
  let states=[{}, {sync_paused:true}], result={updated_count:1,retryable:1};
  context.fetch=async(url,options)=>{
    requests.push({url,...options});
    if(url==='/review/sync-retry-all'){
      if(result.status)return response({detail:'已请求同步，请稍后查看结果。'},result.status);
      states=[{},{}];
      return response(result);
    }
    if(url==='/review/sync-retry')return response({updated:true});
    if(url==='/review/automation')return response({health:healthy});
    if(url.startsWith('/review/mailboxes/unified?'))return response({
      threads:[],total:0,sources:boxes.map((box,i)=>({...box,sync:states[i]}))
    });
    throw Error('Unexpected request '+url);
  };
  const load=()=>run('load(false,false,true)');
  await load();
  assert.deepEqual(Object.keys(run('mailSync.sources[1]')).sort(),['channel','email','id','sync']);
  assert.equal(hidden('health-strip'),false);
  assert.equal(element('auto-status').textContent,'运行异常');
  assert.match(element('health-impact').textContent,/secondary@example\.test/);
  for(const id of ['health-action','health-panel-action']){
    assert.equal(hidden(id),false);
    assert.equal(element(id).textContent,'立即重试');
  }
  const retry=element('health-action').onclick;
  await Promise.all([retry(),retry()]);
  const posts=requests.filter(r=>r.method==='POST');
  assert.equal(posts.length,1);
  assert.equal(posts[0].url,'/review/sync-retry-all');
  assert.equal('X-Mailbox-Id' in posts[0].headers,false);
  assert.equal(posts[0].headers['X-Workbench-Actor'],'operator-a');
  assert.equal(element('health-feedback').textContent,'全部异常邮箱同步已恢复。');
  assert.equal(hidden('health-strip'),true);
  assert.equal(element('auto-status').textContent,'运行正常');
  states=[{},{error:'gmail_rate_limited',sync_error:'gmail_rate_limited',can_retry:false,next_sync:1900000000}];
  await load();
  assert.equal(element('auto-status').textContent,'运行异常');
  assert.equal(hidden('health-strip'),false);
  assert.match(element('health-impact').textContent,/secondary@example\.test.*冷却.*下次检查.*\d{2}:\d{2}/);
  assert.ok(hidden('health-action')&&hidden('health-panel-action'));
  states=[{},{error:'TimeoutError',sync_error:'sync_failed',can_retry:false,next_sync:1900000000}];
  await load();
  assert.equal(hidden('health-strip'),false);
  assert.ok(hidden('health-action'));
  states[1].can_retry=true;
  await load();
  assert.equal(hidden('health-action'),false);
  const probe={auto_recovering:true,error:'TransportError',can_retry:true};
  states=[{},probe];await load();
  const copy='网络瞬断，系统将自动低频探测恢复，也可手动立即重试。';
  assert.ok(element('health-impact').textContent.includes(copy));
  assert.equal(element('health-action').textContent,'立即重试');
  states=[{older_paused:true},probe];await load();
  assert.equal(element('health-action').textContent,'全部立即重试');
  assert.match(element('health-impact').textContent,/primary@example\.test.*secondary@example\.test/);
  result={updated_count:1,retryable:2};
  element('draft-list').scrollTop=120;
  await element('health-panel-action').onclick();
  assert.match(element('health-feedback').textContent,/已恢复 1\/2/);
  assert.equal(requests.at(-1).url,'/review/automation');
  // A background automation poll starts during POST and finishes after the fresh read.
  const normalFetch=context.fetch;
  const pending=holdFetch();
  const staleList=load(),listRequest=pending.shift();
  assert.match(listRequest.url,/^\/review\/mailboxes\/unified\?/);
  const done=element('health-action').onclick();
  assert.equal(pending[0].url,'/review/sync-retry-all');
  const stale=run('refreshAutomation()');
  assert.equal(pending[1].url,'/review/automation');
  const recovered={status:'updated',sync_error:null,sync_paused:false,auto_recovering:false,
                   older_paused:false,older_error:false,can_retry:false};
  pending[0].resolve(response({updated_count:2,retryable:2,results:boxes.map(b=>({...recovered,id:b.id}))}));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(pending.length,3);
  assert.equal(pending[2].url,'/review/automation');
  pending[2].resolve(response({health:healthy}));
  await done;
  pending[1].resolve(response({health:{...healthy,sync_error:'sync_failed',can_retry:true}}));
  await stale;
  assert.equal(run('automation.health.sync_error'),undefined);
  assert.equal(run('mailSync.sources[1].sync.auto_recovering'),false);
  assert.equal(run('mailSync.paused.length'),0);
  assert.equal(element('draft-list').scrollTop,120);
  assert.equal(hidden('health-strip'),true);
  assert.equal(element('health-feedback').textContent,'全部异常邮箱同步已恢复。');
  // An older list may still update rows, but must not restore the paused banner.
  listRequest.resolve(response({total:1,threads:[{thread_id:'late-row',mailbox_id:boxes[1].id,
    mailbox_email:boxes[1].email,mailbox_revision:1}],
    sources:boxes.map((box,i)=>({...box,sync:i?{sync_paused:true,can_retry:true}:{}}))}));
  await staleList;
  assert.equal(run('rows[0].thread_id'),'late-row');
  assert.equal(run('mailSync.sources[1].sync.sync_paused'),false);
  assert.equal(hidden('health-strip'),true);
  assert.equal(element('auto-status').textContent,'运行正常');
  // Ignore a late result after another tab changes the active operator.
  run("mailSync.sources[1].sync={sync_paused:true,can_retry:true};renderOperational()");
  const switched=element('health-action').onclick();
  run("status.user.id='operator-b'");
  pending[3].resolve(response({updated_count:1,retryable:1,results:[{...recovered,id:'secondary'}]}));
  await switched;
  assert.equal(pending.length,4);
  assert.equal(run('mailSync.sources[1].sync.sync_paused'),true);
  assert.equal(element('health-feedback').textContent,'');
  context.fetch=normalFetch;
  element('draft-list').scrollTop=0;
  states=[{error:'storage_low'},{auto_recovering:true,error:'gmail_rate_limited'}];await load();
  assert.ok(hidden('health-action'));
  run("setMailSync({paused:['secondary@example.test 邮件同步已重试 3 次，已暂停']})");
  assert.equal(hidden('health-action'),false);
  result={status:429};
  await element('health-action').onclick();
  assert.match(element('health-feedback').textContent,/已请求同步/);
  assert.equal(element('health-action').disabled,false);
  result={updated_count:0,retryable:1};
  run("mailSync={};automation.health={...healthy,sync_error:'sync_failed',auto_recovering:true,can_retry:true};renderOperational()");
  assert.ok(element('health-impact').textContent.includes(copy));
  await element('health-action').onclick();
  assert.equal(requests.filter(r=>r.method==='POST').at(-1).url,'/review/sync-retry-all');
  assert.match(element('health-feedback').textContent,/尚未确认同步成功/);
  run("mailboxDirectory.unified_inbox=false;automation.health={...healthy,sync_error:'sync_failed',auto_recovering:true,can_retry:true};renderOperational()");
  assert.equal(element('health-impact').textContent,copy);
  await element('health-action').onclick();
  assert.equal(requests.filter(r=>r.method==='POST').at(-1).url,'/review/sync-retry');
}
async function checkApi(){
  const api=run('api'),bar='global-loading-bar',pending=holdFetch();
  assert.ok(hidden(bar));
  for(const path of ['/review/automation','/review/status?poll=1','/review/auth-state']){
    const poll=api(path);
    assert.ok(hidden(bar),path);
    pending.shift().resolve(response({}));
    await poll;assert.ok(hidden(bar));
  }
  const first=api('/review/mailbox'),second=api('/review/drafts/r1');
  assert.equal(hidden(bar),false);
  pending.pop().resolve(response({}));await second;
  assert.equal(hidden(bar),false,'the older request is still pending');
  pending.shift().resolve(response({}));await first;assert.ok(hidden(bar));

  async function failure(path,method,finish,endpoint,code,status,requestId=''){
    const request=api(path,method);
    assert.equal(hidden(bar),false);
    finish(pending.shift());
    await assert.rejects(request,error=>{
      assert.equal(error.name,'Error');
      assert.equal(error.code,code);
      assert.equal(error.status,status);
      assert.equal(error.requestId,requestId);
      assert.equal(error.endpoint,endpoint);
      assert.match(error.time,clockTime);
      return true;
    });
    assert.ok(hidden(bar));
  }
  const denied=({resolve})=>resolve(response({detail:'预览已过期'},409,
    {'X-Error-Code':'PREVIEW_EXPIRED','X-Request-Id':'req-expired'}));
  for(const [path,method,endpoint] of [
    ['/review/send-previews/one-use-token?mailbox_id=private','DELETE','DELETE /review/send-previews/[redacted]'],
    ['/review/customers/alice@example.com/history','GET','GET /review/customers/[redacted]/history'],
    ['/review/customers/bob%40example.com?cursor=private','GET','GET /review/customers/[redacted]']
  ])await failure(path,method,denied,endpoint,'PREVIEW_EXPIRED',409,'req-expired');
  const path='/review/mailbox?q=private',endpoint='GET /review/mailbox';
  await failure(path,'GET',({reject})=>reject(Object.assign(Error('aborted'),{name:'AbortError'})),
    endpoint,'CLIENT_TIMEOUT',0);
  await failure(path,'GET',({resolve})=>resolve(new Response('<html>bad gateway</html>',
    {status:502,headers:{'X-Request-Id':'req-html'}})),endpoint,'CLIENT_INVALID_RESPONSE',502,'req-html');
  await failure(path,'GET',({reject})=>reject(new TypeError('offline')),endpoint,'CLIENT_NETWORK_ERROR',0);
}
async function checkPreview(){
  const pending=holdFetch(),send=element('send'),original=send.textContent;
  assert.ok(original);
  const path='/review/drafts/r1/prepare-send';
  function start(){
    const task=send.onclick();
    assert.equal(pending.length,1);
    assert.equal(pending[0].url,path);
    assert.equal(pending[0].method,'POST');
    checkButton('send',true,'核验预览中…');
    return task;
  }
  const failed=start(),reason='无法核验预览，请重试。';
  pending.shift().resolve(response({detail:reason},503,{'X-Error-Code':'PREVIEW_FAILED','X-Request-Id':'req-preview'}));
  await failed;
  checkButton('send',false,original);
  assert.equal(send.disabled,false);
  assert.equal(element('confirmation').open,false);
  assert.equal(hidden('error-banner'),false);
  assert.equal(hidden('toast'),false);
  assert.equal(element('toast').textContent,reason);
  const title=element('error-banner-title').textContent,meta=element('error-banner-meta').textContent;
  assert.equal(title,'预览发送失败');
  assert.equal(element('error-banner-message').textContent,reason);
  assert.match(html,/id="error-banner-meta" class="error-banner-meta"/);
  assert.match(html,/\.error-banner-meta\s*\{[^}]*font-family:[^;}]*\bmonospace\b/);
  for(const value of ['PREVIEW_FAILED','HTTP 503','req-preview','POST '+path])assert.ok(meta.includes(value),value);
  assert.match(meta,/\b\d\d:\d\d:\d\d\b/);

  const copied=[],copy=element('error-copy');
  context.navigator.clipboard={writeText:async text=>copied.push(text)};
  await copy.onclick();
  assert.deepEqual(copied,[[title,reason,meta].join('\n')]);
  assert.equal(element('toast').textContent,'已复制报错信息。');
  for(const clipboard of [undefined,{writeText(){throw Error('denied')}},{writeText:async()=>{throw Error('denied')}}]){
    if(clipboard)context.navigator.clipboard=clipboard;
    else delete context.navigator.clipboard;
    element('toast').textContent='';
    await copy.onclick();
    assert.equal(element('toast').textContent,'复制失败，请手动复制报错信息。');
    assert.equal(hidden('error-banner'),false);
    assert.equal(element('error-banner-meta').textContent,meta);
  }
  element('error-dismiss').onclick();
  assert.ok(hidden('error-banner'));
  for(const field of ['title','message','meta'])assert.equal(element('error-banner-'+field).textContent,'');
  assert.equal(copy.onclick,null);

  const success=start();
  pending.shift().resolve(response({token:'preview',draft:run('selected')}));
  await success;
  checkButton('send',false,original);
  assert.equal(element('confirmation').open,true);
  element('cancel').onclick();
}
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

  checkViewLoading();
  await checkApi();
  await checkPreview();

  // Typing never writes; one explicit save captures only the clicked version.
  const waiters=[];
  context.fetch=async(url,options)=>{const body=JSON.parse(options.body||'{}');calls.push({url,method:options.method,body});return await new Promise(resolve=>waiters.push(()=>resolve({ok:true,json:async()=>({id:'r1',thread_id:'t1',subject:'Re: Question',to:'customer@example.com',body:body.body,reply_body:body.body,revision:'c'.repeat(64),thread_revision:'b'.repeat(64),turns:[]})})));};
  const beforeTyping=calls.length;
  element('editor').value='First edit';element('editor').oninput();
  assert.equal(calls.length,beforeTyping);
  assert.equal(element('send').disabled,false);
  const saveIcon=element('save').innerHTML;
  assert.match(saveIcon,/<svg\b/);
  const saving=run('save()');await new Promise(resolve=>setImmediate(resolve));
  assert.equal(waiters.length,1);
  checkButton('save',true,'');
  assert.equal(element('save').innerHTML,saveIcon);
  element('editor').value='Newer edit while saving';element('editor').oninput();
  waiters.shift()();assert.equal(await saving,true);
  checkButton('save',false,'');
  assert.equal(element('save').innerHTML,saveIcon);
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
  checkButton('save',false,'');
  assert.equal(element('save').innerHTML,saveIcon);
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
  await checkThreadSummary();
  await checkUnifiedRecovery();
  console.log('Thread summary checks passed: cached card, safe text, toggle, scoped POST, polling, scroll guard, stale responses and cancellation.');
  console.log('Workbench UI checks passed: escaped mail, folded quotes, manual save, discard on switch, automatic selected-thread preparation, send consent, unified sync recovery.');
})().catch(error=>{console.error(error);process.exitCode=1});
