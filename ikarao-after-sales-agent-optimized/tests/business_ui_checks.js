// Synthetic DOM checks of the exact server-inlined feature script, no browser/network.
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict'),path=require('path');
const html=fs.readFileSync(path.join(__dirname,'../app/static/workbench.html'),'utf8');
const features=fs.readFileSync(path.join(__dirname,'../app/static/workbench_features.js'),'utf8');
// Read-only probes for block-scoped autosave state in the synthetic tabs.
const observedFeatures=features.replace(/}\s*$/, `
  globalThis.orderModelsWith=(messageId,models=[])=>{
    customerData.profile.product_summary_sources.product.message_id=messageId;
    customerData.inquiry.models=models;
    return consultationModels();
  };
  globalThis.autosaveState=()=>({
    record:replyRecord,timer:journalTimers.get(replyRecord?.key),
    scheduled:journalTimers.has(replyRecord?.key),pending:activeSync.get(replyRecord?.key)
  });
  globalThis.finishActivationPoll=()=>{
    scheduleProfilePoll(customerRequest,customerThread,6);
    return customerData.activation.reason;
  };
}`);
const script=html.match(/<script[^>]*>([\s\S]*?)<\/script>/)[1].replace('/*__FEATURES__*/',observedFeatures).replace(/\ninit\(\);/,'\n');
const elements=new Map();
function element(id){
  if(!elements.has(id)){
    const classes=new Set(),children=[],attributes=new Map();
    elements.set(id,{id,value:'',innerHTML:'',textContent:'',disabled:false,checked:false,open:false,files:[],dataset:{},
      style:{setProperty(){}},selectedOptions:[{textContent:'英语'}],addEventListener(){},
      setAttribute(key,value){attributes.set(key,String(value))},getAttribute(key){return attributes.get(key)??null},
      removeAttribute(key){attributes.delete(key);delete this[key]},
      appendChild(node){children.push(node)},replaceChildren(...nodes){children.splice(0,children.length,...nodes)},
      querySelector(selector){return selector==='svg'&&!this.innerHTML.includes('<svg')?null:element(id+selector)},querySelectorAll(){return []},
      classList:{add(...x){x.forEach(v=>classes.add(v))},remove(...x){x.forEach(v=>classes.delete(v))},contains(x){return classes.has(x)},toggle(x,on){const yes=on??!classes.has(x);if(yes)classes.add(x);else classes.delete(x)}},
      showModal(){this.open=true},close(){this.open=false},pause(){},click(){},remove(){},focus(){}});
  }
  return elements.get(id);
}
let handler=async()=>({}),calls=[];
const storage={};
Object.defineProperties(storage,{getItem:{value:key=>storage[key]??null},setItem:{value:(key,v)=>storage[key]=v},removeItem:{value:key=>delete storage[key]}});
function createTab(element){
  return vm.createContext({console,navigator:{onLine:true},localStorage:storage,crypto:require('node:crypto').webcrypto,URLSearchParams,AbortController,Date,Promise,
  document:{getElementById:element,querySelector:element,querySelectorAll:()=>[],createElement:element},
  window:{addEventListener(){}},location:{search:'',hash:'',pathname:'/workbench'},history:{replaceState(){}},
  setTimeout:()=>1,clearTimeout(){},setInterval:()=>1,clearInterval(){},confirm:()=>true,
  fetch:async(url,options)=>{const body=options.body?JSON.parse(options.body):{};calls.push({url,method:options.method,body});return {ok:true,json:async()=>handler(url,options.method,body)}}});
}
const context=createTab(element);
vm.runInContext(script,context);
const run=code=>vm.runInContext(code,context);
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const initial={id:'r1',thread_id:'t1',to:'customer@example.com',body:'Original answer to the customer.\n\nBest regards,\nIkarao Team',reply_body:'Original answer to the customer.\n\nBest regards,\nIkarao Team',
  revision:'a'.repeat(64),thread_revision:'b'.repeat(64),turns:[{id:'m1',sender:'customer@example.com',body:'Question?',is_support:false}]};
async function openDraft(extra={}){
  context.view={...initial,...extra};run(`status={mailbox:'support@example.com',send_enabled:true,user:{id:'staff1',name:'Staff',role:'staff'}};tab='drafts';showDraft(view)`);await tick();await tick();
}
async function checkSendFeedback(){
  const hidden=id=>element(id).classList.contains('hidden');
  const mailbox='support@example.com',reply={...initial,id:'reviewed',thread_id:'reviewed-thread'};
  const compose={...initial,id:'new-mail',thread_id:'new-thread',new_mail:true,subject:'New message'};
  const replyPath='/review/drafts/reviewed',writePath='/review/drafts/new-mail';
  const reason='Gmail 连接已中断，请核对发送状态。';
  const failure=()=>Response.json({detail:reason},{status:502,headers:{
    'X-Error-Code':'GMAIL_CONNECTION_RESET','X-Request-Id':'req-deadbeef'
  }});
  function checkFailure(title,path){
    assert.equal(hidden('error-banner'),false);
    assert.equal(element('error-banner-title').textContent,title);
    assert.equal(element('error-banner-message').textContent,reason);
    const meta=element('error-banner-meta').textContent;
    for(const value of ['GMAIL_CONNECTION_RESET','HTTP 502','req-deadbeef','POST '+path])assert.ok(meta.includes(value),value);
  }
  function checkCleared(){
    for(const id of ['error-banner','confirm-error']){
      assert.ok(hidden(id),id);
      for(const field of ['title','message','meta'])assert.equal(element(id+'-'+field).textContent,'');
    }
  }
  function approve(id){
    element(id).checked=true;element(id).onchange();
  }
  // Hold the actual POST open until the busy state has been observed.
  async function checkPost(id,path,response,token){
    const button=element(id),original=button.textContent,previousFetch=context.fetch;
    const requests=[];
    context.fetch=(url,options)=>url===path?new Promise(resolve=>{
      requests.push({method:options.method,body:JSON.parse(options.body),resolve});
    }):previousFetch(url,options);
    try{
      assert.equal(hidden(id),false);
      assert.equal(button.disabled,false);
      const task=button.onclick();
      await tick();
      assert.equal(requests.length,1,path);
      assert.equal(requests[0].method,'POST');
      if(token)assert.deepEqual(requests[0].body,{token,confirmed:true});
      assert.ok(button.classList.contains('is-loading'));
      assert.equal(button.textContent,id==='write-preview'?'预览中…':'发送中…');
      assert.equal(button.disabled,true);
      if(id==='final-send'){
        assert.equal(element('confirmation').open,true);
        assert.equal(hidden('confirm-progress'),false);
        assert.equal(element('cancel').disabled,true);
      }
      button.onclick();await tick();
      assert.equal(requests.length,1,'repeat click must not submit a second POST');
      if(token&&response.ok){
        // Re-preview already cleared the first failure. Simulate a late diagnostic
        // so the successful send itself must also clear its own feedback.
        const actionKey=id==='final-send'?'send':'write';
        run(`reportFailure(Error('Late failure'),'Retry',{actionKey:'${actionKey}'})`);
        assert.equal(hidden('error-banner'),false);
        if(id==='final-send'){
          run("reportFailure(Error('Late failure'),'Retry',{targetModal:true,actionKey:'send'})");
          assert.equal(hidden('confirm-error'),false);
        }
      }
      requests[0].resolve(response);await task;
      assert.equal(button.classList.contains('is-loading'),false);
      assert.equal(button.textContent,original);
      if(id==='final-send'){
        assert.equal(element('confirmation').open,false);
        assert.ok(hidden('confirm-progress'));
        assert.equal(element('cancel').disabled,false);
      }
    }finally{context.fetch=previousFetch}
  }
  async function verifyDelivery(id,path){
    assert.equal(hidden(id),false);
    await element(id).onclick();
    assert.equal(calls.at(-1).url,path+'/send-status');
    assert.equal(calls.at(-1).method,'GET');
    assert.ok(hidden(id));
  }
  let previews=0;
  handler=async url=>{
    if(url.endsWith('/composer'))return {uploads:[],tracking:false};
    if(url===replyPath+'/prepare-send')return {token:'reply-'+(++previews),draft:reply,mailbox};
    if(url.endsWith('/send-status'))return {state:'blocked'};
    if(url.startsWith('/review/mailbox?'))return {threads:[],total:0};
    if(url==='/review/settings')return {personal:{revision:1,signature:''},company:{revision:1}};
    if(url==='/review/channels')return {channels:[{id:'official',mailbox,available:true,can_compose:true,can_send:true}]};
    if(url==='/review/compose/drafts')return {draft:compose};
    return {};
  };
  element('phone-audio').load=()=>{}; // Successful send switches tabs and resets the audio player.
  await openDraft(reply);
  await element('send').onclick();
  assert.ok(hidden('confirm-progress'));
  approve('approved');
  await checkPost('final-send',replyPath+'/send',failure(),'reply-1');
  assert.equal(element('toast').textContent,reason);
  checkFailure('发送邮件失败',replyPath+'/send');
  assert.ok(hidden('send'));
  await verifyDelivery('verify-send',replyPath);
  checkFailure('发送邮件失败',replyPath+'/send');
  await element('send').onclick();
  checkCleared();
  assert.equal(element('approved').checked,false);
  assert.equal(element('final-send').disabled,true);
  approve('approved');
  await checkPost('final-send',replyPath+'/send',Response.json({status:'sent'}),'reply-2');
  assert.equal(run('tab'),'mail');
  checkCleared();

  // The synthetic DOM does not parse select options, form validity or static labels.
  element('write-language').options=[element('write-language-option')];
  for(const field of ['to','cc','bcc'])element('write-'+field).checkValidity=()=>true;
  for(const id of ['write-preview','write-send']){
    element(id).textContent=html.match(new RegExp('<button[^>]*id="'+id+'"[^>]*>([^<]+)</button>'))[1];
  }
  await element('new-mail').onclick();
  for(const field of ['to','subject','body'])element('write-'+field).value=compose[field];
  await checkPost('write-preview',writePath+'/prepare-send',failure());
  checkFailure('预览新邮件失败',writePath+'/prepare-send');
  async function previewNewMail(token){
    await checkPost('write-preview',writePath+'/prepare-send',Response.json({token,draft:compose,mailbox}));
    checkCleared();
    assert.equal(element('write-send').disabled,true);
    approve('write-approved');
  }
  await previewNewMail('compose-1');
  await checkPost('write-send',writePath+'/send',failure(),'compose-1');
  checkFailure('发送新邮件失败',writePath+'/send');
  assert.ok(hidden('write-preview'));
  await verifyDelivery('write-verify',writePath);
  checkFailure('发送新邮件失败',writePath+'/send');
  await previewNewMail('compose-2');
  await checkPost('write-send',writePath+'/send',Response.json({status:'sent'}),'compose-2');
  assert.equal(element('write-title').textContent,'邮件已发送');
  checkCleared();

  // A lost POST response can be resolved by checking the receipt, without re-previewing.
  const lostReply={...reply,id:'lost-reply',thread_id:'lost-reply-thread'};
  const lostWrite={...compose,id:'lost-write',thread_id:'lost-write-thread'};
  const lostReplyPath='/review/drafts/'+lostReply.id,lostWritePath='/review/drafts/'+lostWrite.id;
  const previousHandler=handler;
  handler=async(url,...args)=>{
    if(url.endsWith('/send-status'))return {state:'sent'};
    if(url===lostReplyPath+'/prepare-send')return {token:'reply-3',draft:lostReply,mailbox};
    if(url==='/review/compose/drafts')return {draft:lostWrite};
    return previousHandler(url,...args);
  };
  element('write-reset').onclick();
  for(const field of ['to','subject','body'])element('write-'+field).value=lostWrite[field];
  await checkPost('write-preview',lostWritePath+'/prepare-send',Response.json({token:'compose-3',draft:lostWrite,mailbox}));
  approve('write-approved');
  await checkPost('write-send',lostWritePath+'/send',failure(),'compose-3');
  checkFailure('发送新邮件失败',lostWritePath+'/send');
  assert.match(element('write-note').textContent,/发送结果未确认/);
  await verifyDelivery('write-verify',lostWritePath);
  assert.equal(element('write-title').textContent,'邮件已发送');
  checkCleared();
  element('write-close').onclick();

  await openDraft(lostReply);
  await element('send').onclick();
  approve('approved');
  await checkPost('final-send',lostReplyPath+'/send',failure(),'reply-3');
  checkFailure('发送邮件失败',lostReplyPath+'/send');
  assert.match(element('delivery-state').textContent,/发送结果未确认/);
  await verifyDelivery('verify-send',lostReplyPath);
  assert.match(element('delivery-state').textContent,/此草稿已发送/);
  checkCleared();
}
(async()=>{
  handler=async(url)=>url.endsWith('/composer')?{uploads:[],tracking:true}:{};
  await openDraft();
  assert.equal(run('dirty()'),false,'effective tracking default does not constitute a human edit');
  assert.equal(element('send').disabled,false);
  assert.ok(!html.includes('id="signature-summary"')&&!html.includes('id="outgoing-signature"'));
  // Preview captures current edits without a hidden Save or any send request.
  element('editor').value='Unsaved text to send directly';element('editor').oninput();
  handler=async(url,method,body)=>url.endsWith('/prepare-send')?{token:'a'.repeat(32),draft:{...initial,body:body.body}}:{};
  await element('send').onclick();
  assert.ok(calls.at(-1).url.endsWith('/prepare-send'));
  assert.equal(calls.at(-1).body.body,'Unsaved text to send directly');
  assert.equal(Object.hasOwn(calls.at(-1).body,'signature'),false);
  assert.equal(calls.filter(c=>c.method==='PUT').length,0);
  assert.equal(element('editor').value,'Unsaved text to send directly');
  assert.equal(element('confirmation').open,true);
  assert.equal(element('confirm-body').textContent,'Unsaved text to send directly');
  await element('cancel').onclick();
  assert.ok(calls.at(-1).url.includes('/send-previews/'));
  assert.equal(calls.at(-1).method,'DELETE');
  assert.equal(run('selected.reply_body'),initial.body);
  assert.equal(calls.some(c=>c.url.endsWith('/send')),false);
  element('editor').value=initial.body;element('editor').oninput();
  handler=async(url,method,body)=>({ ...initial,body:body.body,reply_body:body.body,managed_footer:'Ikarao Team',saved_signature:'Ikarao Team',tracking_enabled:body.tracking,revision:'c'.repeat(64),knowledge_references:[{id:'server-saved-reference',product:'Synthetic',label:'Saved source',value:'Confirmed'}]});
  assert.equal(await run('save()'),true);
  assert.equal(calls.filter(r=>r.method==='PUT').length,1);
  assert.deepEqual(calls.at(-1).body.upload_ids,[]);
  assert.equal(calls.at(-1).body.tracking,true);
  assert.equal(Object.hasOwn(calls.at(-1).body,'signature'),false);
  assert.equal(run('dirty()'),false);assert.equal(element('send').disabled,false);
  assert.equal(run('selected.knowledge_references[0].id'),'server-saved-reference','saved server references take precedence over an unsaved preview');
  assert.equal(calls.some(r=>r.url.endsWith('/send')),false);

  // Absence of saved server evidence must clear locally adopted preview metadata.
  run("selected={...selected,knowledge_references:[{id:'local-preview'}],erp_evidence:{status:'ready',orders:[]}};");
  element('editor').value=initial.body+'\nEdited after adopting preview.';
  handler=async(url,method,body)=>({...initial,reply_body:body.body,body:body.body,saved_signature:'Ikarao Team',tracking_enabled:body.tracking,revision:'e'.repeat(64)});
  assert.equal(await run('save()'),true);
  assert.equal(run('selected.knowledge_references'),undefined);
  assert.equal(run('selected.erp_evidence'),undefined);
  // Restore the saved baseline used by the discard checks below.
  handler=async(url)=>url.endsWith('/composer')?{uploads:[],tracking:false}:{};
  await openDraft({composer_saved:true,saved_signature:'',tracking_enabled:false});

  // Changing mail discards unsaved edits/attachments; it never auto-saves.
  element('editor').value='Unsaved changes';const writes=calls.filter(r=>r.method==='PUT').length;
  await run('cleanToLeave()');assert.equal(element('editor').value,initial.body);
  assert.equal(calls.filter(r=>r.method==='PUT').length,writes);

  // Background rewrite requires adopting the comparison before any edit changes.
  handler=async(url)=>url.endsWith('/composer')?{uploads:[],tracking:false}:url.endsWith('/rewrite-jobs')?{id:'rw_test'}:
     {status:'complete',stage:'Complete',result:{body:'A new full reply for the customer.\n\nBest regards,\nIkarao Team',internal_summary:'Synthetic'}};
  await openDraft({composer_saved:true,saved_signature:'',tracking_enabled:false});
  element('editor').value='Keep my unsaved draft text.';
  await element('rewrite').onclick();
  assert.equal(element('rewrite-preview').open,true);
  assert.equal(element('editor').value,'Keep my unsaved draft text.');
  assert.equal(element('rewrite-old').textContent,'Keep my unsaved draft text.');
  assert.equal(calls.filter(r=>r.method==='PUT').length,writes);
  element('rewrite-apply').onclick();
  assert.equal(element('editor').value,'A new full reply for the customer.\n\nBest regards,\nIkarao Team');assert.equal(run('dirty()'),true);
  assert.equal(element('send').disabled,false,'adopted rewrite can be sent directly');

  handler=async(url)=>url.endsWith('/rewrite-jobs')?{id:'rw_failure'}:{status:'failed',error:'Gmail 暂时限流'};
  const before=element('editor').value;await element('rewrite').onclick();
  assert.equal(element('editor').value,before);assert.ok(element('save-state').textContent.includes('限流'));
  assert.equal(calls.some(r=>r.url.endsWith('/send')),false);

  // Staff can edit personal tracking only.
  handler=async()=>({personal:{revision:0},company:{revision:0},effective_signature:'Ikarao Team'});
  await element('open-settings').onclick();
  assert.equal(element('settings-dialog').open,true);
  assert.equal(element('settings-scope').querySelector('[value="company"]').disabled,true);

  // Replied mail has a direct supplement action. Opening it never calls a model.
  const beforeSupplement=calls.length;
  handler=async(url)=>url.endsWith('/supplement')?{draft:{...initial,body:'\n\nBest regards,\nIkarao Team',reply_body:'\n\nBest regards,\nIkarao Team',manual_supplement:true}}:
      url.endsWith('/composer')?{uploads:[],tracking:false}:{events:[]};
  run("tab='mail';showReplied({...view,revision:undefined,turns:[...view.turns,{is_support:true,body:'Already sent answer.'}]})");
  await tick();assert.equal(element('supplement-reply').classList.contains('hidden'),false);
  await element('supplement-reply').onclick();await tick();await tick();
  assert.equal(element('editor').value,'\n\nBest regards,\nIkarao Team');assert.equal(element('compose-title').textContent,'补充回复');
  assert.equal(element('send').disabled,true,'empty supplement is not sendable');
  element('editor').value='Kind regards,\nIkarao Team';element('editor').oninput();
  assert.equal(element('send').disabled,true,'only a courtesy and team name are not a reply');
  element('editor').value='An additional clarification.\n\nBest regards,\nIkarao Team';element('editor').oninput();
  assert.equal(element('send').disabled,false);
  assert.equal(calls.slice(beforeSupplement).some(c=>c.url.includes('/rewrite-jobs')||c.url.includes('/followup')),false);
  handler=async(url,method,body)=>url.endsWith('/prepare-send')?{token:'supplement',draft:{...initial,body:body.body}}:{};
  await element('send').onclick();
  assert.equal(element('confirm-body').textContent,'An additional clarification.\n\nBest regards,\nIkarao Team');
  assert.equal(Object.hasOwn(calls.at(-1).body,'signature'),false);
  assert.equal(element('final-send').disabled,true);
  await element('cancel').onclick();
  assert.equal(html.includes('data-tab="followups"'),false);

  // The confirmation must show the API's exact final body, including a human-edited legacy closing.
  const manual='已经核对您的资料。\n\n小林（手写备注）',fixedSignature='Ikarao Team';
  handler=async(url,method,body)=>url.endsWith('/composer')?{uploads:[],signature:fixedSignature,tracking:false}:
    url.endsWith('/prepare-send')?{token:'signature-preview',draft:{...initial,id:'legacy-draft',thread_id:'legacy-thread',body:body.body}}:{};
  await openDraft({id:'legacy-draft',thread_id:'legacy-thread',body:manual,reply_body:manual,composer_saved:true,saved_signature:fixedSignature});
  assert.equal(element('editor').value,manual);
  assert.equal(element('editor').value.includes(fixedSignature),false);
  element('editor').value=manual+'，已修改';
  await element('send').onclick();assert.equal(element('confirm-body').textContent,manual+'，已修改');
  await element('cancel').onclick();assert.equal(element('editor').value,manual+'，已修改');
  // Video can be viewed in place, and filename markup remains escaped.
  handler=async()=>({kind:'video',filename:'<video>.mp4',url:'/review/uploads/example/video'});
  await run("openAttachment('upload','file1',0,document.getElementById('test-preview'))");
  assert.equal(element('attachment-video').src,undefined);
  element('attachment-video').play=()=>Promise.resolve();
  element('attachment-video').load=()=>{};
  element('attachment-play').onclick();
  assert.equal(element('attachment-video').src,'/review/uploads/example/video');
  assert.equal(element('attachment-name').textContent,'<video>.mp4');assert.equal(element('attachment-dialog').open,true);
  element('attachment-close').onclick();assert.equal(element('attachment-video').src,undefined);
  // Filtering and permissions are resolved on the full server range, independently of rendered rows.
  const previousFetch=context.fetch,exportCalls=[];
  context.fetch=async(path,opt)=>{
    if(path.startsWith('/review/mailbox/export-count?')){
      const empty=path.includes('q=changed');
      return {ok:true,json:async()=>({status:'ready',messages:empty?0:213,threads:empty?0:107})};
    }
    exportCalls.push({path,body:JSON.parse(opt.body)});
    return {ok:false,status:403,json:async()=>({detail:'当前账号没有导出权限'})};
  };
  run("tab='archive';archiveFilter='notice';rows=[];document.getElementById('search').value='past';resetArchiveExport();displayArchiveExport('notice','past')");
  await tick();assert.equal(element('history-export-count').textContent,'可导出 213 封邮件');
  await element('export-threads').onclick();
  assert.deepEqual(exportCalls,[{path:'/review/mailbox/export-jobs',body:{state:'notice',q:'past',scope:'archive',mode:'conversations',format:'txt'}}]);
  assert.equal(element('toast').textContent,'当前账号没有导出权限');
  run("document.getElementById('search').value='changed';resetArchiveExport();displayArchiveExport('notice','past')");
  assert.equal(element('export-excel').disabled,true);
  run("displayArchiveExport('notice','changed')");await tick();await element('export-excel').onclick();
  assert.equal(exportCalls.length,1);
  let finishOldCount,finishOldExport;
  context.fetch=async(path,opt)=>{
    if(path.includes('export-count')){
      if(path.includes('q=slow'))return new Promise(resolve=>{finishOldCount=()=>resolve({ok:true,json:async()=>({status:'ready',messages:900,threads:99})})});
      return {ok:true,json:async()=>({status:'ready',messages:4,threads:2})};
    }
    return new Promise(resolve=>{finishOldExport=()=>resolve({ok:true,json:async()=>({id:'old',status:'ready',download_url:'/review/mailbox/export-jobs/old/download'})})});
  };
  run("document.getElementById('search').value='slow';resetArchiveExport();displayArchiveExport('notice','slow')");
  run("document.getElementById('search').value='new';resetArchiveExport();displayArchiveExport('notice','new')");
  await tick();finishOldCount();await tick();assert.equal(element('history-export-count').textContent,'可导出 4 封邮件');
  const oldExport=element('export-excel').onclick();
  run("document.getElementById('search').value='latest';resetArchiveExport();displayArchiveExport('notice','latest')");
  finishOldExport();await oldExport;await tick();assert.equal(element('history-export-count').textContent,'可导出 4 封邮件');
  // A mismatched job response must not be offered as a TXT download.
  context.fetch=async()=>({ok:true,json:async()=>({id:'legacy',status:'ready',format:'xlsx',
    messages:4,download_url:'/review/mailbox/export-jobs/legacy/download'})});
  await element('export-excel').onclick();
  assert.equal(element('toast').textContent,'未收到 TXT 文件，请重新导出。');
  // A picker job must always carry either explicit IDs or all minus exceptions, plus its verified snapshot.
  run("archiveRange.picker=newExportPicker();Object.assign(archiveRange.picker,{total:213,snapshot:'test-version'})");
  const selections=[];
  context.fetch=async(url,opt)=>{
    selections.push(JSON.parse(opt.body));
    return {ok:false,status:409,json:async()=>({detail:'历史邮件镜像已更新，请刷新选择列表。'})};
  };
  await run("downloadArchive('messages',archiveRange.picker)");
  assert.equal(selections.length,0,'empty selection cannot fall through to the whole filter');
  run("archiveRange.picker.exceptions.add('page-2-mail');renderPickerControls()");
  assert.equal(element('picker-export').textContent,'导出所选（1 封）');
  assert.equal(element('picker-all').indeterminate,true);
  await run("downloadArchive('messages',archiveRange.picker)");
  assert.deepEqual(selections[0].selection,{kind:'explicit',message_ids:['page-2-mail']});
  assert.equal(selections[0].snapshot,'test-version');
  assert.equal(selections[0].format,'txt');
  assert.equal(element('picker-export').disabled,true,'stale selection cannot start another download');
  assert.equal(element('picker-retry').textContent,'刷新并重新选择');
  run("Object.assign(archiveRange.picker,{stale:false,all:true});renderPickerControls()");
  assert.equal(element('picker-export').textContent,'导出所选（212 封）');
  await run("downloadArchive('messages',archiveRange.picker)");
  assert.deepEqual(selections[1].selection,{kind:'all',excluded_message_ids:['page-2-mail']});
  assert.equal(selections[1].format,'txt');
  run("resetArchiveExport()");
  assert.equal(run("archiveRange"),null);
  run("tab='archive';next='page2';rows=[{id:'1'}];mailSync={phase:'recent'};showListProgress(25712)");
  assert.equal(element('list-state').textContent,'','background archive paging has no status row');
  run("mailSync={error:'gmail_rate_limited',phase:'recent'};showListProgress(25712)");
  assert.ok(element('list-state').textContent.startsWith('Gmail 同步暂缓'));
  run("tab='mail';mailSync={};showListProgress(25712)");
  assert.equal(element('list-state').textContent,'正在自动载入 1 / 25712 封');
  context.fetch=previousFetch;

  // D-02: Amazon comes solely from SN A's shipment, with no manual base channel.
  const amazon={value:'Amazon'},shopify={value:'Shopify'};
  context.Event=Event;
  context.document.querySelectorAll=selector=>selector==='#purchase-channel-options input'?[amazon,shopify]:[];
  element('customer-phone').closest=()=>element('phone-label');
  element('customer-channel').dispatchEvent=()=>true;
  const shipment={thread_id:'shipment',message_id:'m1',serial_number:'A'};
  const profileUrl='/review/threads/shipment/customer-profile';
  handler=async(url,method)=>url.endsWith('/composer')?{uploads:[],tracking:false}:
    url===profileUrl&&method==='GET'?{
      email:initial.to,inquiry:{thread_id:'shipment',email:initial.to,latest_message_id:'m1',revision:1},
      profile:{revision:1,summary_scope:'current_inquiry',product_summary:{serial_number:'A',channel:'Amazon'},
        product_summary_sources:{serial_number:{...shipment,method:'manual'},
          channel:{...shipment,method:'metabase_shipment',reported_values:['Amazon']}}},
      shipment_channel:{...shipment,status:'found',channels:['Amazon']}
    }:{};
  await openDraft({id:'shipment-draft',thread_id:'shipment'});
  for(const channel of ['Shopify','']){
    element('customer-edit').onclick();
    assert.equal(element('customer-serial_number').value,'A');
    assert.equal(amazon.checked,true);
    assert.equal(shopify.checked,false);
    if(channel)shopify.checked=true;
    else amazon.checked=false;
    element('purchase-channel-options').onchange();
    assert.equal(element('customer-channel').value,channel?'Amazon、Shopify':'');
    const start=calls.length;
    await element('customer-profile-save').onclick();
    const puts=calls.slice(start).filter(c=>c.method==='PUT'&&c.url===profileUrl);
    assert.equal(puts.length,1);
    assert.equal(puts[0].body.fields.channel,channel);
  }

  // The saved order projection uses the same six fields and existing edit control.
  const scope={thread_id:'saved-order', message_id:'m1', method:'lingxing_readonly'};
  const orderUrl='/review/threads/saved-order/customer-profile';
  handler=async(url,method)=>url.endsWith('/composer')?{uploads:[],tracking:false}:
    url===orderUrl&&method==='GET'?{
      email:initial.to, inquiry:{thread_id:scope.thread_id,email:initial.to,latest_message_id:'m1',models:[],revision:2},
      profile:{revision:2,summary_scope:'current_inquiry',
        product_summary:{product:'Break X1',channel:'Shopify',order_number:'IKA80004'},
        product_summary_sources:{product:scope,channel:scope,order_number:{...scope,method:'customer_mail'}}}
    }:{};
  await openDraft({id:'order-projection-draft',thread_id:scope.thread_id});
  assert.match(element('consultation-models').innerHTML,/Break X1/);
  assert.match(element('customer-profile-view.device-identifiers').innerHTML,/Shopify/);
  assert.match(element('customer-profile-view.device-purchase').innerHTML,/IKA80004/);
  assert.equal(element('activation-time').textContent,'—');
  element('customer-edit').onclick();
  assert.equal(element('customer-channel').value,'Shopify');
  assert.equal(element('customer-order_number').value,'IKA80004');
  assert.equal(element('customer-serial_number').value,'');
  assert.equal(element('customer-phone').value,'');
  assert.equal(run("orderModelsWith('earlier').length"),0);
  assert.equal(run("orderModelsWith('m1',['Shell S3'])[0]"),'Shell S3');

  const activationScope={thread_id:'activation',message_id:'m1',method:'manual'};
  const serial='BKX2a25120190002';
  let activation={status:'pending',reason:'not_saved'};
  handler=async(url,method)=>url.endsWith('/composer')?{uploads:[],tracking:false}:
    url==='/review/threads/activation/customer-profile'&&method==='GET'?{
      email:initial.to, inquiry:{thread_id:'activation',email:initial.to,latest_message_id:'m1',revision:2},
      profile:{revision:2,summary_scope:'current_inquiry',product_summary:{serial_number:serial},
        product_summary_sources:{serial_number:activationScope}},
      activation
    }:{};
  await openDraft({id:'activation-draft',thread_id:'activation'});
  assert.match(element('activation-status').textContent,/尚无已保存/);
  assert.match(element('activation-time').title,/尚无已保存/);
  assert.equal(run('finishActivationPoll()'),'not_saved');
  assert.equal(element('activation-time').textContent,'—');
  activation={status:'not_found',message_id:'m1',serial_number:serial,environment:'production'};
  await element('customer-retry').onclick();
  assert.match(element('activation-status').textContent,/未匹配到.*激活状态未知/);
  assert.match(element('activation-time').title,/未匹配到.*激活状态未知/);
  assert.equal(element('activation-time').textContent,'—');
  activation={status:'error',reason:'timeout',message_id:'m1',serial_number:serial,environment:'production'};
  await element('customer-retry').onclick();
  assert.match(element('activation-time').title,/后台查询超时/);
  assert.equal(element('activation-time').textContent,'—');

  // P1 #1: simulate Tab A's completed sync in shared storage while B still edits rev1.
  const recordsFor=thread=>Object.values(storage).map(value=>JSON.parse(value)).filter(r=>r.resource[1]===thread);
  const editor=element('editor');
  handler=async url=>url.endsWith('/composer')?{uploads:[],tracking:false}:{};
  await openDraft({id:'shared-draft',thread_id:'shared',revision:'rev1'});
  editor.value='Tab B first edit';editor.oninput();
  const [base]=recordsFor('shared');
  const synced={...base,editId:'tab-a',pending:false,draft:{...base.draft,revision:'rev2'},
    fields:{...base.fields,body:'Tab A synced text'}};
  storage.setItem(base.key,JSON.stringify(synced));
  assert.equal(run('selected.revision'),'rev1');
  editor.value='Tab B continuing to type';editor.oninput();
  const copies=recordsFor('shared');
  assert.equal(copies.length,2);
  assert.deepEqual(JSON.parse(storage.getItem(base.key)),synced);
  const fork=copies.find(r=>r.key!==base.key);
  assert.equal(fork.paused,true);
  assert.equal(fork.draft.revision,'rev1');
  assert.equal(fork.fields.body,editor.value);

  // P1 #2: a newer customer turn freezes the editor and preserves even the last keystroke.
  element('draft-list').getBoundingClientRect=()=>({top:0,bottom:600});
  await openDraft({id:'stale-draft',thread_id:'stale',latest_customer_message_id:'m1'});
  assert.equal(editor.readOnly,false);
  editor.value='Unsaved reply';editor.oninput();
  handler=async url=>url==='/review/mailbox/visible'?{items:[
    {thread_id:'stale',reply_state:'pending',latest_customer_message_id:'m2'}
  ]}:{};
  const refresh=run('syncVisibleRows()');
  editor.value+=' before refresh finished';
  await refresh;
  assert.equal(run('selected.stale'),true);
  assert.equal(editor.readOnly,true);
  assert.equal(element('send').disabled,true);
  const [paused]=recordsFor('stale');
  assert.equal(paused.paused,true);
  assert.equal(paused.resource[2],'m1');
  assert.equal(paused.fields.body,'Unsaved reply before refresh finished');
  assert.equal(editor.value,paused.fields.body);
  editor.oninput(); // A delayed input event cannot resume or replace the paused copy.
  assert.equal(editor.readOnly,true);
  assert.deepEqual(recordsFor('stale'),[paused]);

  // 3B P2-1: keep each tab's in-memory state while sharing the real journal.
  const journal='ikarao.working-draft.v1/',marker='ikarao.working-draft-synced.v1/';
  const sharedView={id:'marker-draft',thread_id:'marker',revision:'rev1'};
  handler=async(url,method,body)=>method==='PUT'?
    {...initial,...sharedView,revision:'rev2',body:body.body,reply_body:body.body}:
    url.endsWith('/composer')?{uploads:[],tracking:false}:{};
  const tabB=createTab(id=>element('tabB:'+id)),editorB=element('tabB:editor');
  vm.runInContext(script,tabB);
  tabB.view={...initial,...sharedView};
  tabB.session=run('status');
  vm.runInContext("status=session;tab='drafts';showDraft(view)",tabB);
  await tick();
  editorB.value='Tab B first edit';editorB.oninput();
  const [firstEdit]=recordsFor('marker');
  assert.equal(firstEdit.draft.revision,'rev1');
  await openDraft(sharedView); // A restores the shared edit, then makes its own.
  assert.equal(editor.value,editorB.value);
  editor.value='Tab A committed text';editor.oninput();
  const {key,editId}=JSON.parse(storage.getItem(firstEdit.key));
  assert.notEqual(editId,firstEdit.editId);
  assert.equal(await run('save()'),true); // awaits syncRecord
  assert.equal(run('selected.revision'),'rev2');
  assert.equal(storage.getItem(key),null);
  const receipt=JSON.parse(storage.getItem(key.replace(journal,marker)));
  assert.equal(receipt.editId,editId);
  assert.equal(receipt.draftId,sharedView.id);
  assert.equal(receipt.revision,'rev2');
  assert.equal(vm.runInContext('selected.revision',tabB),'rev1');
  editorB.value='Tab B continued on rev1';editorB.oninput();
  const [forkKey]=Object.keys(storage).filter(k=>k.startsWith(key+'/'));
  assert.ok(forkKey);
  assert.equal(storage.getItem(key),null);
  const conflict=JSON.parse(storage.getItem(forkKey));
  assert.equal(conflict.paused,true);
  assert.equal(conflict.draft.revision,'rev1');
  assert.equal(conflict.fields.body,editorB.value);
  editor.value='Tab A continued on rev2';editor.oninput();
  assert.deepEqual(Object.keys(storage).filter(k=>k.startsWith(key+'/')),[forkKey]);
  const continued=JSON.parse(storage.getItem(key));
  assert.equal(continued.draft.revision,'rev2');
  assert.ok(!continued.paused);
  assert.equal(continued.fields.body,editor.value);
  assert.deepEqual(JSON.parse(storage.getItem(forkKey)),conflict);

  // 3B P2-1: rev2 supersedes rev1, but a fresh server rev3 is not stale.
  assert.deepEqual(receipt.prevRevisions,['rev1']);
  const newer={id:'newer-draft',thread_id:'newer',revision:'rev3'};
  tabB.view={...initial,...newer,revision:'rev1'};
  vm.runInContext('showDraft(view)',tabB);
  await tick();
  const mainKey=vm.runInContext('resourceKey(journalOwner(),replyResource())',tabB);
  storage.setItem(mainKey.replace(journal,marker),JSON.stringify({
    ...receipt,draftId:newer.id,resource:vm.runInContext('replyResource()',tabB)
  }));
  await openDraft(newer);
  assert.equal(run('selected.revision'),'rev3');
  assert.equal(run('autosaveState().record'),null);
  assert.equal(storage.getItem(mainKey),null);
  // Type in B first so only the marker can cause the fork.
  assert.equal(vm.runInContext('selected.revision',tabB),'rev1');
  editorB.value='Stale rev1 edit';editorB.oninput();
  const staleKey=vm.runInContext('autosaveState().record.key',tabB);
  assert.ok(staleKey.startsWith(mainKey+'/'));
  const staleCopy=JSON.parse(storage.getItem(staleKey));
  assert.equal(staleCopy.paused,true);
  assert.equal(staleCopy.draft.revision,'rev1');
  assert.equal(staleCopy.fields.body,editorB.value);
  assert.equal(storage.getItem(mainKey),null);
  editor.value='Fresh rev3 edit';editor.oninput();
  const fresh=JSON.parse(storage.getItem(mainKey));
  assert.equal(run('autosaveState().record.key'),mainKey);
  assert.equal(!!fresh.paused,false);
  assert.equal(fresh.draft.revision,'rev3');
  assert.equal(fresh.fields.body,editor.value);
  assert.deepEqual(Object.keys(storage).filter(k=>k.startsWith(mainKey+'/')),[staleKey]);
  assert.deepEqual(JSON.parse(storage.getItem(staleKey)),staleCopy);

  // 3B P2-1: A synced the very edit B restored, without changing its edit ID.
  const sameEditView={id:'same-edit',thread_id:'same-edit',revision:'rev1'};
  tabB.view={...initial,...sameEditView};
  const resource=vm.runInContext('replyResource(view)',tabB);
  const primaryKey=vm.runInContext('resourceKey(journalOwner(),replyResource(view))',tabB);
  const sharedEdit={...firstEdit,key:primaryKey,resource,editId:'E1',draft:{...firstEdit.draft,id:sameEditView.id}};
  storage.setItem(primaryKey,JSON.stringify(sharedEdit));
  vm.runInContext('showDraft(view)',tabB);
  await tick();
  assert.equal(vm.runInContext('autosaveState().record.editId',tabB),'E1');
  storage.removeItem(primaryKey);
  storage.setItem(primaryKey.replace(journal,marker),JSON.stringify({
    ...receipt,resource,draftId:sameEditView.id,editId:'E1',revision:'rev2',prevRevisions:['rev1']
  }));
  editorB.value='Tab B kept editing E1';editorB.oninput();
  const copyKey=vm.runInContext('autosaveState().record.key',tabB);
  assert.ok(copyKey.startsWith(primaryKey+'/'));
  assert.equal(storage.getItem(primaryKey),null);
  const copy=JSON.parse(storage.getItem(copyKey));
  assert.equal(copy.paused,true);
  assert.equal(copy.draft.revision,'rev1');
  assert.equal(copy.fields.body,editorB.value);

  // 3B P1-2: A took the primary key while B was comparing its paused copy.
  vm.runInContext("showDraft({...view,revision:'rev2'})",tabB);
  await tick();
  assert.equal(vm.runInContext('autosaveState().record.key',tabB),copyKey);
  for(const terminal of [false,true]){
    const live={...sharedEdit,editId:'E2',pending:!terminal,terminal,draft:{...sharedEdit.draft,revision:'rev2'},
      fields:{...sharedEdit.fields,body:'Newer Tab A edit'}};
    storage.setItem(primaryKey,JSON.stringify(live));
    await element('tabB:opening-use-edited').onclick();
    assert.equal(storage.getItem(primaryKey),JSON.stringify(live));
    const message='另一标签页已有新的本机编辑，请先处理后再恢复本页副本。';
    assert.deepEqual(JSON.parse(storage.getItem(copyKey)),{...copy,paused:true,message});
    assert.equal(element('tabB:save-state').textContent,message);
    assert.equal(element('tabB:toast').textContent,message);
  }
  storage.removeItem(primaryKey);
  await element('tabB:opening-use-edited').onclick();
  await tick();
  assert.equal(storage.getItem(copyKey),null);
  const migrated=JSON.parse(storage.getItem(primaryKey));
  assert.equal(migrated.paused,false);
  assert.equal(migrated.draft.revision,'rev2');
  assert.equal(migrated.fields.body,copy.fields.body);

  // A replaces the primary edit while B's comparison is still showing E1.
  const pausedEdit={...sharedEdit,paused:true};
  storage.setItem(primaryKey,JSON.stringify(pausedEdit));
  const tabBTimeout=tabB.setTimeout;
  tabB.setTimeout=callback=>callback;
  vm.runInContext('showDraft(view)',tabB);
  await tick();
  element('tabB:compare-existing').onclick();
  assert.equal(element('tabB:opening-conflict').open,true);
  assert.equal(element('tabB:opening-edited').textContent,pausedEdit.fields.body);
  const restoreTimer=vm.runInContext('autosaveState().timer',tabB);
  const replacement={...sharedEdit,editId:'E2',paused:false,fields:{...sharedEdit.fields,body:'Tab A replacement',cc:'team@example.com'}};
  context.localStorage.setItem(primaryKey,JSON.stringify(replacement));
  const beforeRestore=calls.length;
  await element('tabB:opening-use-edited').onclick();
  assert.equal(editorB.value,replacement.fields.body);
  assert.equal(element('tabB:cc').value,'team@example.com');
  assert.equal(storage.getItem(primaryKey),JSON.stringify({...replacement,paused:true}));
  assert.equal(vm.runInContext('autosaveState().record.editId',tabB),'E2');
  assert.equal(vm.runInContext('autosaveState().timer',tabB),restoreTimer);
  restoreTimer();
  await tick();
  assert.equal(calls.slice(beforeRestore).filter(c=>c.method==='PUT').length,0);
  assert.equal(element('tabB:toast').textContent,'另一标签页已有新的本机编辑，请先核对后再恢复。');
  assert.equal(element('tabB:opening-conflict').open,true);
  assert.equal(element('tabB:opening-edited').textContent,'抄送 team@example.com\n\n'+replacement.fields.body);
  element('tabB:opening-cancel').onclick();
  editorB.value+=' + Tab B';editorB.oninput();
  const afterCancel=JSON.parse(storage.getItem(primaryKey));
  assert.equal(afterCancel.fields.body,'Tab A replacement + Tab B');
  assert.equal(afterCancel.fields.cc,'team@example.com');
  assert.equal(afterCancel.paused,true);
  tabB.setTimeout=tabBTimeout;

  // A bound reply owns all fields, even if an older client retained partialFields.
  async function compareLocalReplacement(next,serverView=tabB.view){
    storage.setItem(primaryKey,JSON.stringify({...pausedEdit,draft:undefined,partialFields:['body']}));
    tabB.serverView=serverView;
    tabB.localView={...tabB.view,localReply:true,revision:null,bcc:'original@example.com'};
    vm.runInContext('pendingThreadId=view.thread_id;showDraft(localView);displayOpeningReply(serverView)',tabB);
    assert.equal(vm.runInContext('selected===localView',tabB),true);
    assert.equal(editorB.value,pausedEdit.fields.body);
    assert.equal(tabB.localView.localEdited,true);
    element('tabB:compare-existing').onclick();
    assert.equal(element('tabB:opening-conflict').open,true);
    storage.setItem(primaryKey,JSON.stringify(next));
    await element('tabB:opening-use-edited').onclick();
    assert.equal(element('tabB:opening-conflict').open,true);
  }
  const boundEdit={...replacement,partialFields:['cc'],fields:{body:'Tab A bound body',cc:'cc@example.com',bcc:''}};
  await compareLocalReplacement(boundEdit);
  assert.equal(editorB.value,'Tab A bound body');
  assert.equal(element('tabB:cc').value,'cc@example.com');
  assert.equal(element('tabB:bcc').value,'');
  element('tabB:opening-cancel').onclick();
  editorB.value+=' + Tab B';editorB.oninput();
  assert.equal(JSON.parse(storage.getItem(primaryKey)).fields.body,'Tab A bound body + Tab B');
  element('tabB:compare-existing').onclick();
  await element('tabB:opening-use-edited').onclick();
  await tick();
  assert.equal(Object.hasOwn(JSON.parse(storage.getItem(primaryKey)),'partialFields'),false);

  // Preview the server body, but keep untouched local fields until confirmation.
  const serverView={...tabB.view,reply_body:'Server reply for comparison',bcc:'server-bcc@example.com'};
  const ccOnly={...boundEdit,fields:{body:'Ignored partial body',cc:'onlycc@example.com',bcc:''}};
  delete ccOnly.draft;
  await compareLocalReplacement(ccOnly,serverView);
  const serverBody=vm.runInContext('draftText(serverView)',tabB);
  assert.equal(element('tabB:opening-edited').textContent,'抄送 onlycc@example.com\n密送 original@example.com\n\n'+serverBody);
  assert.equal(editorB.value,vm.runInContext('draftText(localView)',tabB));
  assert.equal(element('tabB:cc').value,'onlycc@example.com');
  assert.equal(element('tabB:bcc').value,'original@example.com');
  assert.equal(tabB.localView.localEdited,false);
  await element('tabB:opening-use-edited').onclick();
  await tick();
  assert.equal(vm.runInContext('selected===serverView',tabB),true);
  assert.equal(editorB.value,serverBody);
  assert.equal(element('tabB:cc').value,'onlycc@example.com');
  assert.equal(element('tabB:bcc').value,'server-bcc@example.com');
  const rebound=JSON.parse(storage.getItem(primaryKey));
  assert.equal(rebound.fields.body,serverBody);
  assert.equal(rebound.fields.cc,'onlycc@example.com');
  assert.equal(rebound.fields.bcc,'server-bcc@example.com');
  assert.equal(rebound.draft.revision,sameEditView.revision);
  assert.equal(Object.hasOwn(rebound,'partialFields'),false);

  // Missing composer fields inherit the server snapshot, never E1's local overrides.
  const serverFile={id:'srv-1',filename:'server.pdf',size:10};
  handler=async url=>url.endsWith('/composer')?{uploads:[serverFile],tracking:false}:{};
  storage.setItem(primaryKey,JSON.stringify({...pausedEdit,files:[{id:'e1-file',filename:'e1.pdf',size:20}],tracking:true}));
  vm.runInContext('showDraft(view)',tabB);
  await tick();
  assert.match(element('tabB:upload-list').innerHTML,/e1-file/);
  assert.equal(element('tabB:track-mail').checked,true);
  element('tabB:compare-existing').onclick();
  const withoutComposer={...replacement};
  delete withoutComposer.files;
  delete withoutComposer.tracking;
  storage.setItem(primaryKey,JSON.stringify(withoutComposer));
  await element('tabB:opening-use-edited').onclick();
  assert.equal(editorB.value,replacement.fields.body);
  element('tabB:opening-cancel').onclick();
  editorB.value+=' + Tab B';editorB.oninput();
  const restoredComposer=JSON.parse(storage.getItem(primaryKey));
  assert.equal(restoredComposer.fields.body,'Tab A replacement + Tab B');
  assert.deepEqual(restoredComposer.files,[serverFile]);
  assert.equal(restoredComposer.tracking,false);

  // 3B P1: fire the actual autosave timer, then freeze the view before the PUT settles.
  const originalTimeout=context.setTimeout;
  const timers=[];
  context.setTimeout=callback=>timers.push(callback);
  for(const status of [200,503]){
    const draft={...initial,id:'race-'+status,thread_id:'race-'+status,revision:'rev1',latest_customer_message_id:'m1'};
    handler=async url=>url.endsWith('/composer')?{uploads:[],tracking:false}:
      url==='/review/mailbox/visible'?{items:[{thread_id:draft.thread_id,reply_state:'pending',latest_customer_message_id:'m2'}]}:{};
    await openDraft(draft);
    let settlePut;
    context.fetch=(url,options)=>{
      if(options.method!=='PUT'||url!=='/review/drafts/'+draft.id)return previousFetch(url,options);
      const {body}=JSON.parse(options.body);
      return new Promise(resolve=>{
        settlePut=()=>resolve({ok:status===200,status,json:async()=>status===200?
          {...draft,revision:'rev2',body,reply_body:body}:{detail:'Service unavailable'}});
      });
    };
    editor.value='In-flight edit '+status;editor.oninput();
    const [{key:raceKey}]=recordsFor(draft.thread_id);
    timers.pop()(); // captureRecord scheduled this autosave on input.
    assert.equal(typeof settlePut,'function');
    await run('syncVisibleRows()');
    const frozen=JSON.parse(storage.getItem(raceKey));
    assert.equal(frozen.paused,true);
    assert.equal(frozen.fields.body,editor.value);
    assert.equal(run('selected.stale'),true);
    assert.equal(editor.readOnly,true);
    timers.length=0;
    settlePut();await tick();
    assert.equal(run('selected.stale'),true);
    assert.equal(editor.readOnly,true);
    assert.deepEqual(JSON.parse(storage.getItem(raceKey)),frozen);
    assert.equal(timers.length,0,'paused edit must not be rescheduled');
    const committed=JSON.parse(storage.getItem(raceKey.replace(journal,marker)));
    assert.equal(committed?.revision,status===200?'rev2':undefined);
    context.fetch=previousFetch;
  }
  // 3B P1: readOriginal stale + 503, and a late empty-body /working-text/ PUT.
  for(const empty of [false,true]){
    const id=empty?'working-text-race':'read-original-race';
    handler=async url=>url.endsWith('/composer')?{uploads:[],tracking:false}:
      url==='/review/mailbox/visible'?{items:[{thread_id:id,reply_state:'pending',latest_customer_message_id:'m2'}]}:{};
    await openDraft({id,thread_id:id,revision:'rev1',latest_customer_message_id:'m1'});
    let settlePut;
    context.fetch=(url,options)=>{
      if(options.method!=='PUT')return previousFetch(url,options);
      const body=JSON.parse(options.body);
      assert.equal(url,empty?'/review/working-text/'+run('autosaveState().record.shadowSlot'):'/review/drafts/'+id);
      assert.equal(body.body,editor.value);
      return new Promise(resolve=>{
        settlePut=()=>resolve({ok:empty,status:empty?200:503,json:async()=>empty?
          {edit_id:body.edit_id}:{detail:'Service unavailable'}});
      });
    };
    editor.value=empty?'':'Edit before readOriginal marked stale';editor.oninput();
    timers[run('autosaveState().timer')-1]();
    assert.equal(typeof settlePut,'function');
    const pending=run('autosaveState().pending');
    if(empty){
      await run('syncVisibleRows()');
      assert.equal(run('autosaveState().record.paused'),true);
      assert.match(element('save-state').textContent,/对话已有新来信或状态变更/);
    }else{
      run('selected.stale=true');
      assert.ok(!run('autosaveState().record.paused'));
      assert.ok(!run('readRecord(autosaveState().record.key).paused'));
    }
    assert.equal(run('selected.stale'),true);
    assert.equal(run('autosaveState().scheduled'),false);
    const hint=element('save-state').textContent;
    settlePut();await pending;
    assert.equal(run('autosaveState().record.paused'),true);
    assert.equal(run('readRecord(autosaveState().record.key).paused'),true);
    assert.equal(element('save-state').textContent,hint);
    assert.doesNotMatch(element('save-state').textContent,/待同步，将自动重试/);
    assert.equal(run('autosaveState().scheduled'),false);
    context.fetch=previousFetch;
  }
  context.setTimeout=originalTimeout;

  // 3B P2-2: isolate storage and count even temporary writes of the untouched cached text.
  const journalWrites=[];
  context.localStorage={
    getItem(k){return this[k]??null},
    setItem(k,v){if(k.startsWith(journal))journalWrites.push(k);this[k]=v},
    removeItem(k){delete this[k]}
  };
  handler=async url=>url==='/review/mailbox/visible'?{items:[
    {thread_id:'cached',reply_state:'no_reply',latest_customer_message_id:'m1'}
  ]}:{};
  await openDraft({id:'cached-draft',thread_id:'cached',revision:null,latest_customer_message_id:'m1',
    localReply:true,savedSnapshot:true,localEdited:false});
  assert.equal(editor.value,initial.body);
  assert.equal(run('selected.localEdited'),false);
  assert.equal(run('dirty()'),false);
  await run('syncVisibleRows()');
  assert.equal(run('selected.stale && selected.noReplyConflict'),true);
  assert.deepEqual(journalWrites,[]);
  assert.deepEqual(Object.keys(context.localStorage).filter(k=>k.startsWith(journal)),[]);

  // 3B P2-2: a legacy placeholder needs saving but has no human edits.
  handler=async url=>url.endsWith('/composer')?{uploads:[],tracking:false}:
    url==='/review/mailbox/visible'?{items:[{thread_id:'legacy',reply_state:'no_reply',latest_customer_message_id:'m1'}]}:{};
  await openDraft({id:'legacy-draft',thread_id:'legacy',saved:false,legacy_machine_placeholder:true,latest_customer_message_id:'m1'});
  assert.equal(run('dirty()'),true);
  assert.equal(editor.value,initial.body);
  await run('syncVisibleRows()');
  assert.equal(run('selected.stale && selected.noReplyConflict'),true);
  assert.deepEqual(journalWrites,[]);
  assert.deepEqual(Object.keys(context.localStorage).filter(k=>k.startsWith(journal)),[]);

  // 3B P1-1: readOriginal freezes the view before autosave; focus cannot revive it.
  await openDraft({id:'focus-draft',thread_id:'focus',revision:'rev1'});
  const originalClear=context.clearTimeout,activeTimers=new Set();
  context.setTimeout=callback=>{activeTimers.add(callback);return callback};
  context.clearTimeout=callback=>activeTimers.delete(callback);
  editor.value='Edit before focus';editor.oninput();
  const {record:focusEdit,timer:focusTimer}=run('autosaveState()');
  assert.ok(activeTimers.has(focusTimer));
  const beforeFocus=calls.length;
  run('patchRecord(autosaveState().record.key,{retryAt:Date.now()+60000});selected.stale=true;updateSend()');
  const frozenEdit=JSON.parse(context.localStorage.getItem(focusEdit.key));
  assert.equal(frozenEdit.paused,true);
  assert.equal(frozenEdit.retryAt,0);
  assert.equal(activeTimers.has(focusTimer),false);
  run('resumeJournal()');
  assert.equal(activeTimers.size,0);
  // Even an unpaused record from another tab must fail the view-level guard.
  context.localStorage.setItem(focusEdit.key,JSON.stringify(focusEdit));
  run('resumeJournal()');
  assert.equal(activeTimers.size,0);
  assert.equal(run('journalEligible(readRecord(autosaveState().record.key))'),false);
  focusTimer();await tick(); // Simulate a callback already queued before cancellation.
  assert.equal(activeTimers.size,0);
  assert.equal(calls.slice(beforeFocus).some(c=>c.method==='PUT'),false);
  context.setTimeout=originalTimeout;context.clearTimeout=originalClear;
  context.localStorage=storage;

  await checkSendFeedback();
  console.log('Business UI checks passed: direct unsaved send preview/cancel without Save, supplement composer, discard, rewrite comparison, staff settings and video preview.');
})().catch(e=>{console.error(e);process.exitCode=1});
