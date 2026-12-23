// Synthetic mailbox for click-to-editor checks. Layered over workbench_ui_fixture.js.
function bootFastInbox(){
  const originalFetch=window.fetch;
  const inbox=Array.from({length:20},(_,i)=>{
    const num=String(i+1).padStart(2,'0'),tid='case'+num,mid='message'+num,email='case'+num+'@example.test';
    const files=i===1?[{filename:'Setup photo.png'},{filename:'Recording.mp4'},{filename:'Receipt.pdf'}]:[];
    const turns=[{id:mid,sender:email,body:i===1?'My speaker loses audio during playback. I attached a setup photo, recording and receipt. Can you help me check the next step?':'I have a question about my speaker.',attachments:files}];
    const thread={thread_id:tid,subject:i===1?'Audio drops during playback':'Speaker question '+num,turns,latest_customer_message_id:mid,thread_revision:'tr-'+tid};
    const readings=files.map((f,index)=>({...f,message_id:mid,index,status:['read','unsupported','retryable_error'][index],retryable:index===2,error:['','当前不支持解析此视频','读取连接暂时中断'][index]}));
    return {thread,readings,email,body:i===1?'Hi,\n\nThanks for describing the audio dropout. Does it happen with every audio source, or only with one input? That will help us narrow down the cause.':i===19?'Previously saved reply for case20.':''};
  });
  const decisions=new Map();
  const row=v=>({id:v.thread.thread_id,thread_id:v.thread.thread_id,reply_state:v.state||'pending',latest_customer_message_id:v.thread.latest_customer_message_id,subject:v.thread.subject,customer:v.email,has_agent_draft:!!v.body});
  const draft=v=>({...v.thread,id:'d-'+v.thread.thread_id,to:v.email,revision:'rev-'+v.thread.thread_id,body:v.body,reply_body:v.body,attachment_readings:v.readings,draft_source:'agent',...v.flags,saved_signature:'Demo Support',composer_saved:true});
  window.fetch=async(path,opt={})=>{
    const url=new URL(path,'http://fixture.test'),route=url.pathname,method=opt.method||'GET',body=JSON.parse(opt.body||'{}');
    const tid=route.match(/(?:threads\/|drafts\/d-)(case\d+)/)?.[1],entry=inbox.find(v=>v.thread.thread_id===tid);
    let result,code=200;
    if(route.endsWith('/presence')||route.endsWith('/staged-uploads'))return originalFetch(path,opt);
    if(route==='/review/mailbox'){
      const q=(url.searchParams.get('q')||'').toLowerCase();
      const state=url.searchParams.get('state');
      const listSource=state==='no_reply'?[...decisions.values()].filter(d=>d.active).map(d=>({...row(inbox.find(v=>v.thread.thread_id===d.thread_id)),reply_state:'no_reply',latest_customer_message_id:d.message_id,disposition:d})):
        inbox.map(v=>{const r=row(v),d=decisions.get(r.latest_customer_message_id);return d?.active?{...r,reply_state:'no_reply',disposition:d}:r}).filter(r=>state==='all'||r.reply_state===state);
      const list=listSource.filter(v=>(v.subject+' '+v.customer).toLowerCase().includes(q));
      result={threads:list,total:list.length,next_page_token:''};
    }else if(route==='/review/mailbox/export-count'){
      result={status:'ready',messages:51,threads:20};
    }else if(route==='/review/mailbox/export-messages'){
      const offset=Number(url.searchParams.get('offset'));
      if(offset && url.searchParams.get('snapshot')!=='demo-snapshot')throw Error('Expected the same export snapshot');
      const messages=Array.from({length:51},(_,i)=>({message_id:'mail-'+i,subject:'Synthetic message '+i}));
      result={snapshot:'demo-snapshot',messages:messages.slice(offset,offset+50),next_offset:offset?null:50};
    }else if(route==='/review/mailbox/export-jobs'&&method==='POST'){
      const selection=body.selection;
      const total=selection.kind==='all'?51-selection.excluded_message_ids.length:selection.message_ids.length;
      result={status:'ready',id:'synthetic',messages:total,format:'txt',download_url:'/review/mailbox/export-jobs/synthetic/download'};
    }else if(/^\/review\/jobs\/job-case(?:06|08)$/.test(route)){
      const target=inbox.find(row=>'/review/jobs/job-'+row.thread.thread_id===route);
      result={status:'completed',result:{results:[{action:'draft_created',thread_id:target.thread.thread_id,message_id:target.thread.latest_customer_message_id,draft_id:draft(target).id}]}};
    }else if(route==='/review/rewrite-jobs/synthetic'){
      result={status:'complete',result:fx.rewritePreview};
    }else if(!entry)return originalFetch(path,opt);
    else if(route.endsWith('/rewrite-jobs')&&method==='POST'){
      fx.rewritePreview={...entry.rewrite,reviewed_preview_id:'a'.repeat(32),revision:body.revision,saved:false};
      result={id:'synthetic',status:'queued'};
    }
    else if(route.endsWith('/disposition')&&method==='PUT'){
      const message=route.split('/').at(-2),old=decisions.get(message),active=body.action==='no_reply';
      if(fx.failDisposition){code=503;result={detail:'模拟服务暂时不可用'}}
      else if((body.revision!=null&&old?.revision!==body.revision)||(active&&entry.thread.latest_customer_message_id!==message)){
        code=409;result={detail:'来信版本已变化'};
      }else{
        const disposition={thread_id:tid,message_id:message,revision:(old?.revision||0)+1,active,actor:'Demo',updated_at:1};
        decisions.set(message,disposition);result={disposition};
      }
    }else if(route.endsWith('/prepare-reply')){
      const d=decisions.get(entry.thread.latest_customer_message_id);
      if(d?.active)result={status:'no_reply',thread:entry.thread,disposition:d};
      else if(fx.notice===tid)result={status:'notice',reason:'shopify_payout',thread:entry.thread};
      else if(fx.openError===tid){code=503;result={detail:'服务暂时不可用'}}
      else result=(entry.body&&fx.provisionalOnly!==tid)||fx.emptyReady===tid?{status:'ready',draft:draft(entry)}:{status:'preparing',job_id:fx.jobThread===tid?'job-'+tid:null,thread:entry.thread,provisional:entry.provisional||{message_id:entry.thread.latest_customer_message_id,body:'',language:'en',thread_revision:entry.thread.thread_revision}};
    }else if(route.endsWith('/manual-draft')){
      if(body.message_id!==entry.thread.latest_customer_message_id){code=409;result={detail:'最新来信已变化'}}
      else result={draft:draft(entry),existing:!!entry.body};
    }else if(route.endsWith('/retry-attachments')){entry.readings[2]={...entry.readings[2],status:'read',error:'',retryable:false};result={attachment_readings:entry.readings}}
    else if(route.endsWith('/customer-profile'))result={email:entry.email,profile:{fields:{},revision:1,purchases:[],...entry.profile},candidates:[],inquiry:{email:entry.email,thread_id:tid,models:[],revision:1,...entry.inquiry}};
    else if(route.endsWith('/attachments/0/preview'))result={kind:'image',filename:entry.thread.turns[0].attachments[0].filename};
    else if(route.endsWith('/composer'))result={uploads:[],tracking:false};
    else if(route.endsWith('/prepare-send'))result={token:'demo',draft:{...draft(entry),body:body.body}};
    else if(method==='GET'&&/^\/review\/drafts\/d-case(?:06|08)$/.test(route))result={...draft(entry),body:'Old job reply\n\nBest regards,\nIkarao Team',reply_body:'Old job reply\n\nBest regards,\nIkarao Team'};
    else if(method==='PUT'&&route.startsWith('/review/drafts/')){
      if(entry.rewrite&&(entry.rewrite.body===body.body||body.reviewed_preview_id==='a'.repeat(32)))entry.flags={...entry.flags,support_plan:entry.rewrite.support_plan};
      entry.body=body.body;result=draft(entry);
    }
    else if(route==='/review/threads/'+tid){
      const mid=url.searchParams.get('message_id');
      result=mid?{...entry.thread,selected_message_id:mid,selected_message:entry.thread.turns.find(t=>t.id===mid),reply_state:entry.state||'pending'}:entry.thread;
    }
    else throw Error('Unexpected synthetic route '+route);
    fx.calls.push({path:route,method,body});const key=method+' '+route;
    if(fx.holds.has(key))await new Promise(resolve=>fx.waiters.set(key,resolve));
    return {ok:code<400,status:code,json:async()=>result};
  };
  status={mailbox:'support@example.test',send_enabled:true,user:{id:'demo-staff',name:'Lin Demo',username:'lin.demo',role:'staff'}};
  $('mailbox').textContent=status.mailbox;showAccountIdentity(status.user);
  $('auto-status').textContent='自动起草 · 已暂停';$('mode-badge').textContent='合成邮件';$('mode-badge').classList.remove('hidden');
  fx.inbox=inbox;
  if(location.hash==='#slow')fx.hold('/review/threads/case01/prepare-reply','POST');
  return changeTab('drafts').then(()=>{if(location.hash==='#attachments')return openRow('case02')});
}
