// Synthetic data only. Used by workbench_layout_ui_checks.py and its offline preview.
// This fixture replaces fetch; it cannot read Gmail, call models, or send mail.
window.fixture={calls:[],holds:new Map(),waiters:new Map(),failSave:false,role:'admin'};
const fx=window.fixture;
fx.settings={personal:{revision:1,signature:'Demo Support'},company:{revision:2,signature:'Demo Team',tracking_default:false},effective_signature:'Ikarao Team'};
fx.user={id:'demo-user',name:'示例客服',username:'demo.staff',revision:2,active:true};
fx.member={id:'demo-member',name:'Example Teammate',username:'demo.member',revision:1,active:true,role:'staff'};
const source={message_id:'demo-mail-1',thread_id:'alpha',date:'2026-12-03',method:'mail'};
fx.profiles={
 alpha:{email:'alex@example.test',profile:{revision:7,updated_at:1796256000,fields:{name:'Alex Demo',language:'English',phone:'+1 202 555 0100',address:'18 Example Lane\nDemo City, 00000',note:'合成资料，仅用于界面验收',serial_number:'DEMO-OCR-SN'},sources:{name:source,serial_number:{...source,attachment:'Synthetic invoice.png'},phone:{method:'manual',actor:'示例客服',date:1796256000}},conflicts:[{field:'phone',current:'+1 202 555 0100',suggested:'+1 202 555 0199',source}],purchases:Array.from({length:12},(_,i)=>({id:'purchase-'+i,channel:i%2?'Amazon':'独立站',order_number:'DEMO-ORDER-'+String(i+1).padStart(3,'0'),product:i%2?'Break X2 · V2':'Shell S2 · V1',serial_number:'DEMO-SN-'+i,address:'Example address '+i+' · '+('长地址用于检验换行。'.repeat(i===11?12:1)),sources:{order_number:source}}))},candidates:[{field:'serial_number',value:'DEMO-NEW-SN',...source},{field:'product',value:'Model Two',purchase_order:'ORDER-2',...source},{field:'order_number',value:'ORDER-1',purchase_order:'ORDER-1',...source},{field:'order_number',value:'ORDER-2',purchase_order:'ORDER-2',...source},{field:'channel',value:'Unassigned channel',...source},{field:'product',value:'Unassigned model',...source}]},
 beta:{email:'blair@example.test',profile:{revision:3,fields:{name:'Blair Demo',language:'Deutsch'},purchases:[{id:'beta-order',order_number:'BETA-ONLY',product:'Break X1 · V1'}]},candidates:[]}
};
fx.erp={status:'partial',revision:4,updated_at:1796256000,expires_at:1796256600,retry_at:1796256030,cached:true,identity_email:'alex@example.test',
 sn:{status:'not_exposed',message:'当前只读工具未开放订单与机器SN关系；已有客户凭证SN保留原来源。'},
 orders:[{id:'erp-one',order_number:'DEMO-ERP-001',platform:'Amazon',store_name:'Demo Store A',match_status:'confirmed',match_basis:['exact_buyer_email','exact_order_number','platform_context'],updated_at:1796256000,
  items:[{sku:'DEMO-SKU-X2',asin:'DEMO-ASIN',title:'Break X2',quantity:1,product_mapping:{status:'ambiguous',hardware_required:true,source:'active_product_knowledge'}}],
  sn_status:'not_exposed',serial_numbers:[],order_status:'Shipped',purchase_time:'2026-12-01',tracking:{status:'found',tracking_records:[{carrier_name:'Demo Carrier',tracking_number:'DEMO-TRACKING',status_name:'In transit',last_event:'Synthetic scan'}]},after_sales:{status:'not_found'},sources:[{method:'lingxing_readonly',updated_at:1796256000}]},
 {id:'erp-two',order_number:'DEMO-ERP-002',platform:'独立站',store_name:'Demo Store B',match_status:'manual_confirmed',match_basis:['human_verified'],updated_at:1796256000,
  items:[{sku:'DEMO-SKU-S2',title:'Shell S2',quantity:1,product_mapping:{status:'matched',model:'Shell S2 · V1',hardware_required:false,source:'active_product_knowledge_exact_alias'}}],
  sn_status:'not_maintained',serial_numbers:[],order_status:'Completed',tracking:{status:'permission_denied'},after_sales:{status:'found',work_orders:[{work_order_no:'DEMO-AFTER-SALES',type_name:'Refund request',status_name:'Pending human review'}]},sources:[{method:'lingxing_readonly',updated_at:1796256000}]}],
 candidates:[{id:'candidate-1',order_number:'CANDIDATE-ORDER',platform:'Amazon',store_name:'Demo Store C',match_status:'needs_confirmation',reason:'买家邮箱未匹配，订单号仅为线索，需人工核实',sn_status:'not_exposed',address:'MUST-NOT-RENDER-ADDRESS',phone:'MUST-NOT-RENDER-PHONE',items:[{title:'MUST-NOT-RENDER-PRODUCT'}],serial_numbers:['MUST-NOT-RENDER-SN']}]};
fx.profiles.alpha.erp=JSON.parse(JSON.stringify(fx.erp));
fx.profiles.beta.erp={status:'ready',revision:1,updated_at:1796256000,identity_email:'blair@example.test',orders:[],candidates:[],sn:{status:'unknown'}};
fx.profiles.alpha.profile.conflicts.push({field:'purchases.purchase-0.serial_number',current:'DEMO-OCR-SN',suggested:'DEMO-ERP-SN',source:{method:'lingxing_readonly',date:1796256000,match_basis:['human_verified']}});
// Synthetic classifications: repeated evidence rows are never purchase counts.
fx.profiles.alpha.profile.product_summary={product:'',serial_number:'',channel:'',order_number:'',phone:'+1 202 555 0100',ambiguous_fields:['product','serial_number','channel','order_number']};
fx.profiles.alpha.profile.purchase_count=null;fx.profiles.alpha.profile.device_count=null;
fx.profiles.alpha.profile.purchases.forEach((r,i)=>{r.record_kind=i<2?'erp_confirmed':'clue';r.ownership_status=i<2?'erp_confirmed':'unknown';if(i<2)r.erp_link_id=i?'erp-two':'erp-one'});
fx.profiles.alpha.profile.product_clues=fx.profiles.alpha.profile.purchases.slice(2);fx.profiles.alpha.profile.purchases=fx.profiles.alpha.profile.purchases.slice(0,2);
fx.profiles.beta.profile.product_summary={product:'Break X1 · V1',serial_number:'',channel:'',order_number:'BETA-ONLY',phone:'',ambiguous_fields:[]};
fx.profiles.beta.profile.purchases[0].record_kind='order_identified';fx.profiles.beta.profile.purchases[0].ownership_status='customer_stated';
for(const [id,entry] of Object.entries(fx.profiles)){
 entry.inquiry={thread_id:id,email:entry.email,revision:1,models:id==='alpha'?['Break X2','Shell S3']:[],manual:false,source:{method:'current_customer_message',message_id:'demo-current'}};
 entry.profile.summary_scope='current_inquiry';entry.profile.product_summary_sources={};
}
fx.profiles.alpha.profile.product_summary={};
fx.profiles.beta.profile.product_summary={serial_number:'DEMO-B-SN',order_number:'BETA-ONLY'};
fx.profiles.beta.profile.product_summary_sources={
 serial_number:{thread_id:'beta',method:'attachment_ocr',reading_status:'read',reading_reliability:'text',attachment:'Demo receipt.pdf'},
 order_number:{thread_id:'beta',method:'customer_mail',message_id:'demo-current'}
};
const draft=(id)=>({id:'draft-'+id,thread_id:id,to:fx.profiles[id].email,subject:id==='alpha'?'Comparing Break X2 and Shell S3':'Device setup · synthetic conversation',
 body:id==='alpha'?"Hi Alex,\n\nThanks for considering Break X2 and Shell S3 for your karaoke evenings. Do you have a particular feature or budget in mind? We can tailor the comparison to what matters most to you.\n\nBest regards,\nIkarao Team":'Hi Blair'+',\n\nThank you for the details. Please share a short video of the indicator so our support team can review the next step.\n\nBest regards,\nIkarao Team',revision:'a'.repeat(64),thread_revision:'b'.repeat(64),composer_saved:true,saved_signature:'',tracking_enabled:false,
 turns:[{id:'demo-old',sender:fx.profiles[id].email,body:'An earlier synthetic question.',date:'2026-12-02',is_support:false},{id:'demo-current',sender:fx.profiles[id].email,body:id==='alpha'?'Hi Ikarao team,\n\nI am comparing Break X2 and Shell S3 for karaoke at home and small get-togethers. Could you help me understand the main differences before I decide?\n\nThank you,\nAlex':'Hello support,\n\nMy order is BETA-ONLY and my serial number is DEMO-B-SN.\n'+('My microphone will not charge. I already tried swapping the charging slots.\n'.repeat(24))+'\nPlease help. This is synthetic preview data.',date:'2026-12-03',is_support:false}],
 support_plan:id==='alpha'?{current_emotion:'E2',peak_emotion:'E3',priority:4}:undefined,
 erp_status:'partial',erp_evidence:JSON.parse(JSON.stringify(fx.erp)),knowledge_status:'matched',knowledge_requires_version:true,knowledge_references:[{product:'Break X2 · V2',label:'<img src=x onerror="window.pwned=1">',value:'<script>window.pwned=1</script> & /',source_id:'demo-source',source:'Demo product specs.xlsx',location:'Spec!C34',version:2}],...fx.draftOverrides?.[id],...fx.savedDrafts?.[id]});
fx.sources=[{id:'demo-source',filename:'Demo product specs.xlsx',version:2,revision:5,active:0,metadata:{fact_count:3,review_count:1,unknown_count:1,image_count:2,warnings:[{location:'Spec!C34',reason:'单元格疑似指令，已隔离；不会执行'},{location:'嵌入图片',reason:'2 张图片未识别；不可视为已完成参数读取'}]}}];
fx.facts=[{id:'f-ready',model_name:'Break X2 · V2',label:'Display',value:'10.1 inch',original_value:'10 inch',category:'Hardware',location:'Spec!F12',status:'ready'},
{id:'f-unknown',model_name:'Break X1 · V1',label:'APK',value:'/',original_value:'/',category:'System',location:'Spec!C22',status:'unknown'},
{id:'f-review',model_name:'Break X1 · V2',label:'Design note',value:'<img src=x onerror="window.pwned=1">',original_value:'<img src=x onerror="window.pwned=1">',category:'Unverified',location:'Spec!C34',status:'review',reason:'疑似指令，隔离'}];
fx.hold=(path,method='GET')=>{const key=method+' '+path;fx.holds.set(key,true);return key};
fx.release=key=>{fx.holds.delete(key);fx.waiters.get(key)?.();fx.waiters.delete(key)};
window.fetch=async(path,options={})=>{
 const method=options.method||'GET',body=JSON.parse(options.body||'{}'),url=new URL(path,'http://fixture.test'),pathname=url.pathname;
 if(pathname.endsWith('/presence')&&method==='PUT'){
   (fx.presenceCalls??=[]).push({path,method,body});
   return {ok:true,json:async()=>({busy:!!fx.colleague&&!body.release})};
 }
 fx.calls.push({path,method,body});let result={},code=200;
 const id=pathname.match(/^\/review\/threads\/(alpha|beta)\//)?.[1];
 if(pathname.endsWith('/customer-profile')){
   if(method==='PUT'){
     if(fx.failSave){code=409;result={detail:'资料已有更新，请重新载入'};fx.failSave=false}
     else {const row=fx.profiles[id].profile;Object.assign(row.fields,body.fields);Object.assign(row.product_summary,body.fields);
       for(const key of Object.keys(body.fields))row.product_summary_sources[key]={method:'manual',actor:'Demo',thread_id:id};row.product_summary.ambiguous_fields=(row.product_summary.ambiguous_fields||[]).filter(k=>!Object.hasOwn(body.fields,k));row.purchases=body.purchases.map((p,i)=>({...row.purchases.find(o=>o.id===p.id),...p,id:p.id||'added-'+i}));row.revision++;
       if(body.inquiry){Object.assign(fx.profiles[id].inquiry,{models:body.inquiry.models,revision:body.inquiry.revision+1,manual:true,source:{method:'manual_inquiry',actor:'Demo'}})}
       result={...row,inquiry:fx.profiles[id].inquiry}}
   }else {
     if(fx.profileFailure){code=503;result={detail:fx.profileFailure}}
     else {if(fx.erpQueue?.length)fx.profiles[id].erp=fx.erpQueue.shift();result=fx.profiles[id]}
   }
 }else if(pathname.endsWith('/customer-profile/erp-refresh')){
   if(fx.erpFailure){code=409;result={detail:fx.erpFailure}}
   else {if(fx.nextErp)fx.profiles[id].erp=JSON.parse(JSON.stringify(fx.nextErp));result=fx.profiles[id].erp}
 }else if(pathname.includes('/customer-profile/erp-links/')){
   if(fx.erpFailure){code=409;result={detail:fx.erpFailure}}
   else {const erp=fx.profiles[id].erp,candidateId=pathname.split('/').at(-1);erp.candidates=erp.candidates.filter(c=>c.id!==candidateId);erp.revision++;if(body.action==='confirm')erp.orders.push({...fx.erp.orders[1],id:candidateId,order_number:'CANDIDATE-ORDER',match_status:'manual_confirmed'});result=erp}
 }else if(pathname.endsWith('/customer-profile/extract'))result=fx.profiles[id];
 else if(pathname.endsWith('/prepare-reply')){
   const d=draft(id),turns=fx.semanticTurns||d.turns;
   result=fx.pausedWithoutDraft===id?{status:'paused',thread:{thread_id:id,subject:d.subject,turns}}:{status:'ready',draft:{...d,turns}};
 }
 else if(pathname.endsWith('/staged-uploads'))result={items:fx.staged?.[pathname.split('/')[3]]||[]};
 else if(pathname.endsWith('/composer'))result={uploads:[],tracking:false};
 else if(method==='PUT'&&/^\/review\/drafts\/draft-(alpha|beta)$/.test(pathname)){
   const id=pathname.split('draft-').at(-1),previous=draft(id);
   if(body.revision!==previous.revision){code=409;result={detail:'草稿已修改'}}
   else {fx.savedDrafts??={};result=fx.savedDrafts[id]={...previous,body:body.body,reply_body:body.body,cc:body.cc||'',bcc:body.bcc||''}}
 }
 else if(pathname.endsWith('/prepare-send'))result={token:'demo-preview-token',draft:{...draft(pathname.includes('alpha')?'alpha':'beta'),body:body.body}};
 else if(pathname.includes('/send-previews/'))result={};
 else if(pathname.endsWith('/send'))throw Error('The fixture forbids sending');
 else if(pathname==='/review/settings'){
   const cfg=fx.settings;
   if(method==='PUT'){
     const src=cfg[body.scope];
     if(body.scope==='company'&&fx.role!=='admin'){code=403;result={detail:'需要管理员权限'}}
     else if(fx.settingsConflict||body.revision!==src.revision){code=409;result={detail:'内容已由其他同事修改，请重新打开后保存。'}}
     else {
       if(body.section==='signature'&&body.scope==='personal'){src.signature=body.signature;src.signature_configured=true}
       else if(body.section==='tracking'&&!Object.hasOwn(body,'signature'))src.tracking_default=body.tracking_default;
       else throw Error('Unexpected settings write');
       src.revision++;
     }
   }
   if(code===200)result=cfg;
 }
 else if(pathname==='/review/profile')result={user:{...fx.user,role:fx.role},mailbox:'support@example.test',permissions:{view_mail:true,edit_drafts:true,send_after_confirmation:true,manage_accounts:fx.role==='admin',manage_product_knowledge:fx.role==='admin'}};
 else if(pathname==='/review/account'&&method==='PUT'){
   if(body.name===fx.member.name){code=409;result={detail:'该姓名已被使用。'}}
   else if(body.revision!==fx.user.revision){code=409;result={detail:'资料已更新。'}}
   else {Object.assign(fx.user,{name:body.name,revision:fx.user.revision+1});result={updated:true,user:{...fx.user,role:fx.role},reauthenticate:false}}
 }
 else if(pathname==='/review/users'&&fx.role==='admin'&&method==='POST'){
   if(body.name===fx.member.name){code=409;result={detail:'该姓名已被使用。'}}
   else {fx.newMember={id:'demo-created',revision:0,active:true,name:body.name,role:body.role};result={created:true}}
 }
 else if(pathname==='/review/users'&&fx.role==='admin')result={users:[fx.member,...(fx.newMember?[fx.newMember]:[])]};
 else if(pathname==='/review/users/demo-member'&&method==='PUT'&&fx.role==='admin'){Object.assign(fx.member,{name:body.name,revision:fx.member.revision+1});result={updated:true,reauthenticate:false}}
 else if(pathname.endsWith('/sources'))result={sources:fx.sources};
 else if(pathname.endsWith('/active')){Object.assign(fx.sources[0],{active:body.enabled?1:0,revision:fx.sources[0].revision+1});result=fx.sources[0]}
 else if(/\/facts\/[^/]+$/.test(pathname)){Object.assign(fx.facts.find(f=>f.id===pathname.split('/').at(-1)),body);fx.sources[0].revision++;result=fx.sources[0]}
 else if(pathname.endsWith('/facts')){const records=fx.facts.filter(f=>!url.searchParams.get('q')||JSON.stringify(f).includes(url.searchParams.get('q')));result={records,total:records.length,next_offset:null,models:fx.facts.map(f=>f.model_name)}}
 else if(pathname.startsWith('/review/history/'))result={events:[]};
 else if(pathname==='/review/automation')result={enabled:false,ready:true};
 else {code=404;result={detail:'Synthetic fixture has no route: '+pathname}}
 result=JSON.parse(JSON.stringify(result));const key=method+' '+pathname;
 if(fx.holds.has(key))await new Promise(resolve=>fx.waiters.set(key,resolve));
 return {ok:code<400,status:code,json:async()=>result};
};
window.fixtureBoot=()=>{
 if(new URLSearchParams(location.search).get('scenario')==='late-serial'){
  const row=fx.profiles.alpha;
  Object.assign(row.inquiry,{models:['Ikarao Break X1'],resolution_status:'resolved',latest_message_id:'demo-current'});
  row.erp.status='ready';
  fx.draftOverrides={alpha:{subject:'Break X1 label',turns:[{
   id:'demo-current',sender:row.email,body:'Here is the label on my Break X1. Can you check it?',
   attachments:[{filename:'label.png',mime_type:'image/png'}]
  }]}};
 }
 status={mailbox:'support@example.test',send_enabled:true,user:{id:'demo-user',name:'示例客服',username:'demo.staff',role:'admin'}};
 rows=['alpha','beta'].map(id=>({thread_id:id,customer:fx.profiles[id].profile.fields.name,subject:draft(id).subject,has_agent_draft:true}));
 $('mailbox').textContent=status.mailbox;showAccountIdentity(status.user);$('mode-badge').textContent='合成数据 · 无真实邮件';$('mode-badge').classList.remove('hidden');$('auto-status').textContent='自动起草 · 已暂停';
 $('manage-users').classList.remove('hidden');
 window.fixtureSetRole=role=>{fx.role=role;status.user.role=role;$('manage-users').classList.toggle('hidden',role!=='admin')};
 showDraft(draft('alpha'));$('board').classList.add('mobile-open');
};
