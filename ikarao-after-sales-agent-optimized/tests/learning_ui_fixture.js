() => {
  const fx=fixture,base=window.fetch;
  const initial={thread_id:'previous',draft_id:'prior',goal:1,id:'one',revision:1,status:'pending',rating:'excellent',
    intent:'microphone',outcome:'resolved',metrics:{rounds:true},edit_ratio:0.1,rules_version:'v2',model:'Demo',
    guidance:'先复用客户已提供的凭证。',kind:'positive',critical_error:false,updated_at:1796256000};
  fx.cases=[initial,{...initial,id:'two',rating:'unknown',outcome:'unknown',edit_ratio:null,metrics:{},guidance:'<img onerror=alert(1)>'},
    {...initial,id:'three',rating:'needs_improvement',outcome:'unresolved',metrics:{rounds:false},rules_version:'v1',
      guidance:'不要重复索取凭证。',kind:'avoid',edit_ratio:0.52,status:'rejected'}];
  fx.reviews=[];fx.feedbackWrites=[];
  window.fetch=async(path,opt={})=>{
    const u=new URL(path,location.href),route=u.pathname,method=opt.method||'GET',body=JSON.parse(opt.body||'{}');
    if(!route.startsWith('/review/learning/')&&!route.startsWith('/review/history/'))return base(path,opt);
    fx.calls.push({path,method,body});
    let result,code=200;
    const rows=fx.noCases?[]:fx.cases;
    if(route.startsWith('/review/history/')){
      const thread=route.split('/').at(-1);
      result={thread_id:thread,events:[{action:'sent',draft_id:'sent-'+thread,created_at:1796256000,data:{actor:'Demo'}}]};
    }else if(fx.scopeDenied||fx.unavailable){code=fx.scopeDenied?403:503;result={detail:'Synthetic error'}}
    else if(route.endsWith('/summary')){
      const count=status=>rows.filter(r=>r.status===status).length;
      result={can_review:fx.role==='admin',total:rows.length,known:rows.length?2:0,unknown:rows.length?1:0,
        resolved:rows.length?1:0,resolved_rate:rows.length ? 0.5 : null,pending:count('pending'),approved:count('approved'),needs_improvement:rows.length?1:0};
    }else if(route.endsWith('/cases')){
      const state=u.searchParams.get('status'),draft=u.searchParams.get('draft_id');
      const records=rows.filter(r=>(!state||state==='all'||state===r.status)&&(!draft||draft===r.draft_id));
      result={total:records.length,records};
    }else if(route.endsWith('/feedback')){
      fx.feedbackWrites.push(body);
      const old=rows.find(r=>r.thread_id===body.thread_id&&r.draft_id===body.draft_id&&r.goal===body.goal);
      if((old?.revision||0)!==(body.revision||0))throw Error('stale feedback');
      result={...body,id:'new',revision:(body.revision||0)+1,status:'pending',rating:'unknown'};
      if(old)Object.assign(old,result);else rows.push(result);
    }else if(route.endsWith('/review')){
      const r=rows.find(r=>r.id===route.split('/').at(-2));
      if(fx.role!=='admin'||body.revision!==r.revision)throw Error('invalid review');
      fx.reviews.push(body);r.revision++;r.status={approve:'approved',reject:'rejected',revoke:'revoked'}[body.action];result=r;
    }else throw Error('Unmocked learning route');
    result=JSON.parse(JSON.stringify(result));
    const key=method+' '+route;
    if(fx.holds.has(key))await new Promise(resolve=>fx.waiters.set(key,resolve));
    return {ok:code===200,status:code,json:async()=>result};
  };
}
