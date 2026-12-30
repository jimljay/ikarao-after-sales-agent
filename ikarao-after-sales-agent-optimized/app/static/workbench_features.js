/* Inlined by the server under the page nonce. Never sends without the existing
   authenticated preview + final confirmation flow. */
{
const callButtonLoading = (id, label, fn) => typeof withButtonLoading === 'function' ? withButtonLoading(id, label, fn) : fn();
const callShowViewLoading = label => typeof showViewLoading === 'function' ? showViewLoading(label) : null;
const callHideViewLoading = token => { if (typeof hideViewLoading === 'function') hideViewLoading(token); };
const callReportFailure = (err, title, opts) => { if (typeof reportFailure === 'function') reportFailure(err, title, opts); };
const callClearFailure = (key='') => { if (typeof clearFailure === 'function') clearFailure(key); };
const callClearModalError = () => { if (typeof clearModalError === 'function') clearModalError(); };

// Keep the page's API errors intact, including retry and delivery state.
async function featureRequest(path,method='GET',...args){
  try{
    if(typeof api!=='function')throw Object.assign(Error('请求功能未加载，请刷新后重试。'),{code:'CLIENT_UNAVAILABLE'});
    return await api(path,method,...args);
  }catch(e){
    const error=e?.message?e:Error('请求失败，请检查网络。');
    error.status??=0;
    error.code||=error.status?'HTTP_'+error.status:error.name==='AbortError'?'CLIENT_TIMEOUT':'CLIENT_NETWORK_ERROR';
    error.requestId??='';
    error.endpoint??=method+' '+(typeof diagnosticPath==='function'?diagnosticPath(path):path.split('?')[0]);
    error.time??=new Date().toTimeString().slice(0,8);
    throw error;
  }
}

let composerState=null, composerServerState=null, composerBaseline='', composerLoading=false, uploading=false;
let settingsData=null, customerData=null, customerThread='', followupData=null, followupThread='';
let composerTask=null,bindingDraft=false,conflictAction='',dispositionBusy=false;
let openingCompareEditId = null;
let rewriteResult=null,rewriteSnapshot=null,rewritePending=false,customerEditing=false;
const editable=()=>tab==='drafts'||tab==='mail'||selected?.thread_id===pendingThreadId;
const fingerprint=()=>JSON.stringify(composerState?{ids:composerState.uploads.map(r=>r.id),tracking:composerState.tracking}:null);
const featureDirty=()=>!!composerState&&fingerprint()!==composerBaseline;
let replyBinding=null,selectionVersion=0;
const originalDirty=dirty, originalUpdateSend=updateSend, originalShowDraft=showDraft;
// Private outbox. Only human input creates records. A worker uses the captured
// owner, recipient mailbox and original revision, never the current DOM.
const journalPrefix='ikarao.working-draft.v1/';
const syncedPrefix='ikarao.working-draft-synced.v1/';
const activeSync=new Map(), journalTimers=new Map(), storageFailures=new Set();
let replyRecord=null, writeRecord=null, fileTransactions=0;
function journalOwner(box=inbox){
  const actor=status.user?.id,email=box?.email||status.mailbox;
  if(demo||!actor||!email||mailboxDirectory&&!liveBox(box))return null;
  return {actor,box:box?{id:box.id,email:box.email,revision:box.revision,available:true,enabled:true}:null,email};
}
function replyResource(v=selected){
  if(!v||(!v.localReply&&!v.revision)||v.new_mail||v.reply_state==='notice')return v?.new_mail&&v.revision?['draft',v.id]:null;
  const mid=latestMessageId(v);
  return mid&&v.thread_id?['reply',v.thread_id,mid,v.manual_supplement&&!v.manual_reply?v.id:'']:v.revision?['draft',v.id]:null;
}
function resourceKey(owner,resource){
  return owner&&resource?journalPrefix+JSON.stringify([owner.actor,owner.box?.id||'',owner.email,...resource]):null;
}
function readRecord(key){return key?JSON.parse(localStorage.getItem(key)):null}
function recordKeys(){return Object.keys(localStorage).filter(k=>k.startsWith(journalPrefix))}
function syncedMarkerKey(key){return syncedPrefix+key.slice(journalPrefix.length)}
function readSyncedMarker(key){
  try{return key?JSON.parse(localStorage.getItem(syncedMarkerKey(key))):null}catch{return null}
}
function writeSyncedMarker(key,info){
  try{localStorage.setItem(syncedMarkerKey(key),JSON.stringify(info))}catch{}
}
function discardRecord(key){
  localStorage.removeItem(key);
  localStorage.removeItem(syncedMarkerKey(key));
}
function noteRecord(r){
  if(!r)return;
  const message=r.message||(r.pending?'已保存到本机 · 待同步':'草稿已同步');
  if(replyRecord?.key===r.key)$('save-state').textContent=message;
  if(writeRecord?.key===r.key&&write&&!write.preview)writeNote(message);
}
function writeRecordData(r){
  localStorage.setItem(r.key,JSON.stringify(r));
  if(replyRecord?.key===r.key)replyRecord=r;
  if(writeRecord?.key===r.key)writeRecord=r;
}
function recordFailure(kind){
  storageFailures.add(kind);
  const message='本机保存失败，请释放浏览器存储空间。当前编辑仍在此页。';
  if(kind==='reply')$('save-state').textContent=message;else writeNote(message,true);
}
function scheduleRecord(key,delay=950){
  clearTimeout(journalTimers.get(key));
  journalTimers.set(key,setTimeout(()=>{journalTimers.delete(key);void syncRecord(key)},delay));
}
function captureRecord(kind,field=null){
  const compose=kind==='write',v=compose?write?.draft:selected,owner=journalOwner(compose?write?.box:inbox);
  if(!owner||compose&&(!write||write.sent||write.uncertain)||!compose&&(!selected||selected.stale||deliveryLocked()))return false;
  const resource=compose?['compose',write.request]:replyResource(v);
  if(!resource){recordFailure(kind);return false}
  const key=resourceKey(owner,resource),old=compose?writeRecord:replyRecord;
  try{
    const persisted=readRecord(key);
    const synced=readSyncedMarker(key);
    // Do not merge two operators' text or let a stale tab take over a newer
    // local edit. Retain its own copy even if Gmail is unavailable.
    const viewRev=v?.revision||'';
    const baseRev=old?.draft?.revision||viewRev;
    const persistedRev=persisted?.draft?.revision||'';
    const supersededBySynced=!persisted&&!!synced&&synced.draftId===(old?.draft?.id||v?.id)&&
      !!baseRev&&baseRev!==synced.revision&&
      Array.isArray(synced.prevRevisions)&&synced.prevRevisions.includes(baseRev);
    const fork=(!!persisted&&persisted.editId!==old?.editId&&(
      persisted.pending||
      (!!persistedRev&&!!baseRev&&persistedRev!==baseRev)||
      (!old&&!!persisted.editId&&(!persistedRev||persistedRev!==viewRev))
    ))||supersededBySynced;
    const ownCopy=old?.key?.startsWith(key+'/');
    // A new fork inherits only this tab's draft, falling back to the open view below.
    const r=fork&&!ownCopy?
      {...old,key:key+'/'+requestUUID(),paused:true,message:'此草稿在另一标签页有修改，本页副本已保留。'}:
      {...(ownCopy?readRecord(old.key):persisted),key:ownCopy?old.key:key};
    Object.assign(r,{owner,resource,kind,request:compose?write.request:undefined,updated:Date.now(),editId:requestUUID(),pending:true,
      fields:compose?newFields():{body:$('editor').value,...replyCopies()},
      language:compose?$('write-language').value:undefined,signature:signatureRevision(compose?writeSettings():settingsData),
      previewId:v?.reviewed_preview_id,files:compose?[...write.files]:composerState?[...composerState.uploads]:r.files,
      tracking:compose?!!v?.tracking_enabled:composerState?.tracking??r.tracking});
    if(!r.draft&&v?.revision)r.draft={id:v.id,revision:v.revision,thread_revision:v.thread_revision};
    if(!r.draft&&!compose){
      r.partialFields=[...new Set([...(r.partialFields||[]),...editedCopies,...(field?[field]:[])])];
      r.verifyOnly=!!(v.savedSnapshot||v.verifying||v.verificationError);r.baseBody??=draftText(v)}
    if(!compose)r.storedReview=!!v?.storedReview;
    if(!r.paused){r.message='';if(!r.retryAt||r.retryAt<=Date.now())r.retryAt=0}
    if(!compose&&currentOriginal(pendingOriginal)&&pendingOriginal.retryAt>(r.retryAt||0))r.retryAt=pendingOriginal.retryAt;
    writeRecordData(r);if(compose)writeRecord=r;else replyRecord=r;
    storageFailures.delete(kind);noteRecord(r);scheduleRecord(r.key);return true;
  }catch{recordFailure(kind);return false}
}
function recordHasField(r,field){
  return !!r?.draft||!r?.partialFields||r.partialFields.includes(field);
}
function sameStoredText(first,second){
  const comparable=text=>{
    const body=(text||'').replace(/\r\n/g,'\n').trim(),footer='\n\n'+defaultReplySignature;
    return body.endsWith(footer)?body.slice(0,-footer.length).trim():body;
  };
  return comparable(first)===comparable(second);
}
function applyReplyRecordToEditor(view,r){
  $('editor').value=recordHasField(r,'body')?(r.fields?.body??''):draftText(view);
  seedHandwrittenSignature=false;
  for(const k of copyFields){
    if(recordHasField(r,k)){$(k).value=r.fields?.[k]||'';editedCopies.add(k)}
    else{$(k).value=view?.[k]||'';editedCopies.delete(k)}
  }
  renderReplyCopies();
  if(view?.localReply)view.localEdited=recordHasField(r,'body');
  if(composerState){
    if(Array.isArray(r.files)){
      composerState.uploads=r.files.map(u=>({...u}));
      composerState.tracking=r.tracking??composerServerState?.tracking??false;
    }else if(composerServerState){
      composerState.uploads=composerServerState.uploads.map(u=>({...u}));
      composerState.tracking=r.tracking??composerServerState.tracking;
    }else{
      composerState.uploads=[];
      composerState.tracking=r.tracking??false;
    }
    renderComposer();
  }
  count();noteRecord(r);
}
function restoreReply(view){
  const key=resourceKey(journalOwner(),replyResource(view));replyRecord=null;
  if(!key||view.stale||view.disposition?.active)return;
  try{
    const copies=recordKeys().filter(k=>k===key||k.startsWith(key+'/')).map(readRecord).sort((a,b)=>b.updated-a.updated);
    const r=copies[0];
    if(r?.terminal&&(view.revision||view.storedReview)&&r.draft?.id===view.id){replyRecord=r;delivery.set(draftKey(view),'unknown');renderDelivery();return}
    if(!r||!r.pending||r.terminal||r.draft&&view.revision&&r.draft.id!==view.id)return;
    if(r.owner.box&&inbox&&!boxEqual(r.owner.box,inbox)){
      r.paused=true;r.message='邮箱授权或设置已变化，请比较本机草稿后继续。';writeRecordData(r);
    }
    if(view.revision&&r.draft&&view.revision!==r.draft.revision){
      r.paused=true;r.message='服务器草稿已有更新，本机修改已保留，请比较版本。';writeRecordData(r);
    }
    if(r.paused&&view.revision&&!view.stale){savedAlternative=view;$('compare-existing').classList.remove('hidden')}
    if(!r.draft&&view.revision&&r.partialFields){
      const changed=new Set(r.partialFields);
      if(!changed.has('body'))r.fields.body=draftText(view);
      for(const k of copyFields)if(!changed.has(k))r.fields[k]=view[k]||'';
      if(!changed.has('body')||[r.fields.body,r.baseBody].includes(draftText(view))){
        r.draft={id:view.id,revision:view.revision,thread_revision:view.thread_revision};r.verifyOnly=false;
        delete r.partialFields;
      }else{
        r.paused=true;r.message='已有不同版本的草稿，本机编辑已保留，请比较。';
        savedAlternative=view;$('compare-existing').classList.remove('hidden');
      }
      writeRecordData(r);
    }
    replyRecord=r;
    applyReplyRecordToEditor(view,r);
    scheduleRecord(r.key);
  }catch{recordFailure('reply')}
}
function restoreWrite(){
  const owner=journalOwner(write?.box);writeRecord=null;if(!owner)return;
  try{
    const candidates=recordKeys().map(readRecord).filter(r=>r?.kind==='write'&&r.owner.actor===owner.actor&&(r.owner.email===owner.email&&r.owner.box?.id===owner.box?.id&&(!mailboxDirectory||liveBox(r.owner.box))));
    const r=candidates.sort((a,b)=>b.updated-a.updated)[0];if(!r)return;
    writeRecord=r;write.uncertain=!!r.terminal;write.request=r.request;write.files=r.files||[];write.draft=r.draft?{...r.draft,new_mail:true}:null;
    for(const [field,text] of Object.entries(r.fields))$('write-'+field).value=text;
    if(r.language)$('write-language').value=r.language;
    if(!r.pending)write.saved=writeKey();
    renderWrite();noteRecord(r);if(r.pending)scheduleRecord(r.key);
  }catch{recordFailure('write')}
}
function resumeJournal(){
  if(demo||!status.user?.id)return;
  try{
    for(const key of recordKeys()){
      if(isStaleReplyKey(key))continue;
      const r=readRecord(key);
      if(r?.owner.actor===status.user.id&&r.pending&&!r.paused&&!r.terminal)scheduleRecord(key);
    }
  }catch{}
}
window.addEventListener('online',resumeJournal);
window.addEventListener('pageshow',resumeJournal);
window.addEventListener('focus',resumeJournal);
function patchRecord(key,patch){
  const r=readRecord(key);if(!r||r.terminal)return null;
  Object.assign(r,patch);writeRecordData(r);return r;
}
function terminalRecord(r,state){
  if(!r)return;
  clearTimeout(journalTimers.get(r.key));
  const stored=readRecord(r.key)||r;
  if(state==='sent'){
    if(stored.shadowSlot&&stored.shadowEdit)
      void featureRequest('/review/working-text/'+stored.shadowSlot+'?edit='+encodeURIComponent(stored.shadowEdit),
        'DELETE',undefined,stored.owner.box,stored.owner.actor).catch(()=>{});
    discardRecord(r.key);if(replyRecord?.key===r.key)replyRecord=null;if(writeRecord?.key===r.key)writeRecord=null;
  }
  else if(['blocked','changed','expired','forbidden'].includes(state)){stored.terminal=false;stored.message='';writeRecordData(stored);scheduleRecord(stored.key)}
  else if(['sending','unknown'].includes(state)){stored.terminal=true;stored.message='发送结果待核对，已停止同步此草稿。';writeRecordData(stored)}
}
holdReplyCooldown=target=>{
  if(!currentOriginal(target)||!replyRecord?.pending)return;
  try{
    const r=readRecord(replyRecord.key);
    if(r?.pending&&r.resource[0]==='reply'&&r.resource[1]===target.thread_id&&r.resource[2]===target.message_id&&target.retryAt>(r.retryAt||0))
      patchRecord(r.key,{retryAt:target.retryAt});
  }catch{recordFailure('reply')}
};
function journalEligible(r){
  if(r&&isStaleReplyKey(r.key))return false;
  if(fileTransactions){if(r)scheduleRecord(r.key);return false}
  if(!r?.pending||r.paused||r.terminal||status.user?.id!==r.owner.actor||navigator.onLine===false)return false;
  if(mailboxDirectory?!liveBox(r.owner.box):r.owner.box||status.mailbox!==r.owner.email)return false;
  // The open editor owns verification and any comparison with a newer cloud draft.
  if(r.key===replyRecord?.key&&(selected?.verifying||!r.draft&&savedAlternative)){
    scheduleRecord(r.key,Math.min(2147483647,Math.max(30000,(r.retryAt||0)-Date.now())));return false;
  }
  if(r.key===replyRecord?.key&&(busy||bindingDraft||savePromise||$('confirmation').open||selected?.verificationBusy)||
     r.key===writeRecord?.key&&(write?.busy||write?.preview)){scheduleRecord(r.key,2000);return false}
  return true;
}
function isStaleReplyKey(key){return key===replyRecord?.key&&!!selected?.stale}
async function syncRecord(key,manual=false){
  if(activeSync.has(key))return activeSync.get(key);
  const run=async()=>{
    let r=readRecord(key);if(!journalEligible(r))return;
    if(r.retryAt>Date.now()){scheduleRecord(key,Math.min(2147483647,r.retryAt-Date.now()));return}
    const call=(path,method,body)=>featureRequest(path,method,body,r.owner.box,r.owner.actor);
    const kind=r.kind;
    let syncingUpload=false;
    try{
      if(r.shadowEdit===r.editId&&!r.shadowAttempt&&!manual)return;
      const checkpoint=r.storedReview&&!manual;
      const incomplete=checkpoint||r.invalidEdit===r.editId||!r.fields.body.trim()||kind==='write'&&(!r.fields.to||!r.fields.subject);
      if(incomplete||r.shadowAttempt){
        const slot=r.shadowSlot||requestUUID();
        const snapshot=r.shadowAttempt||{...r.fields,edit_id:r.editId,previous:r.shadowEdit||null,
          tracking:r.tracking,upload_ids:(r.files||[]).filter(f=>!f.local).map(f=>f.id),
          draft_id:r.draft?.id,thread_id:r.resource[0]==='reply'?r.resource[1]:'',message_id:r.resource[0]==='reply'?r.resource[2]:''};
        patchRecord(key,{shadowSlot:slot,shadowAttempt:snapshot});
        const receipt=await call('/review/working-text/'+slot,'PUT',snapshot);
        const latest=readRecord(key);
        if(!latest||latest.terminal||latest.paused)return;
        if(isStaleReplyKey(key)){updateSend();return}
        if(receipt.edit_id!==snapshot.edit_id)throw Error('工作台草稿版本尚未确认。');
        r=patchRecord(key,{shadowEdit:snapshot.edit_id,shadowAttempt:null});
        if(!r)return;
        if(r.editId!==snapshot.edit_id){scheduleRecord(key);return}
        if(incomplete){
          noteRecord(patchRecord(key,{message:checkpoint?'编辑已保存到工作台，可直接审核':'已保存到工作台，发送前请点击保存草稿或直接预览发送'}));
          callClearFailure('save');return;
        }
      }
      if(!r.draft){
        let result;
        if(kind==='write'){
          if(!Number.isInteger(r.signature?.signature_revision)){
            const prefs=await call('/review/settings','GET');
            if(!signatureReady(prefs))throw Error('发件邮箱签名尚未核实。');
            r=patchRecord(key,{signature:{signature_revision:prefs.personal.revision}});if(!r)return;
          }
          const creation=r.creation||{...r.fields,...r.signature,channel:'official',request_id:r.request,confirmed:true};
          const creationEdit=r.creationEdit||r.editId;
          patchRecord(key,{creation,creationEdit});
          try{result=await call('/review/compose/drafts','POST',creation)}
          catch(e){
            // Validation rejects this envelope before the server claims its creation key.
            // Keep an ambiguous attempt intact, but let a corrected address use the same key.
            if(e.status!==422)throw e;
            patchRecord(key,{creation:null,creationEdit:null,invalidEdit:creationEdit,retryAt:0});
            scheduleRecord(key,0);return;
          }
          if(!result.draft?.new_mail)throw Error('新邮件草稿身份未确认。');
        }else{
          if(r.verifyOnly){
            const found=await call('/review/threads/'+encodeURIComponent(r.resource[1])+'/verified-draft?message_id='+encodeURIComponent(r.resource[2]),'GET');
            if(found.status!=='ready'||!found.draft?.revision)throw Object.assign(Error('云端草稿尚未核实，本机编辑已保留。'),{status:found.status==='missing'?409:503});
            result={draft:found.draft,existing:true,composer:found.composer};
          }
          const [,thread,message]=r.resource;
          result??=await call('/review/threads/'+encodeURIComponent(thread)+'/manual-draft','POST',{message_id:message,confirmed:true});
          if(result.draft?.thread_id!==thread||latestMessageId(result.draft)!==message)throw Object.assign(Error('原来信已变化。'),{status:409});
          const text=draftText(result.draft);
          const matches=r.storedReview?[r.fields.body,r.baseBody].some(value=>sameStoredText(value,text)):
            [r.fields.body,r.baseBody].includes(text);
          if(result.existing&&hasReplyContent(text)&&!matches)
            throw Object.assign(Error('已有不同版本的草稿，请核对。'),{status:409});
        }
        const d=result.draft;if(!d?.id||!d.revision)throw Error('草稿版本未确认。');
        const options=!Array.isArray(r.files)&&result.composer?{files:result.composer.uploads,tracking:result.composer.tracking}:{};
        if(r.storedReview&&r.partialFields)options.fields={...r.fields,
          ...Object.fromEntries(copyFields.filter(k=>!r.partialFields.includes(k)).map(k=>[k,d[k]||'']))};
        r=patchRecord(key,{draft:{id:d.id,revision:d.revision,thread_revision:d.thread_revision},...options});
        if(!r)return;
        if(key===writeRecord?.key&&write){write.draft=d;renderWrite()}
      }
      const did=r.draft.id;
      if(!Array.isArray(r.files)){
        const opts=await call('/review/drafts/'+encodeURIComponent(did)+'/composer','GET');
        r=patchRecord(key,{files:opts.uploads,tracking:opts.tracking});if(!r)return;
      }
      for(const f of r.files.filter(f=>f.local)){
        syncingUpload=true;
        const blob=await fileStorage('get',f.id);if(!blob)throw Object.assign(Error('本机附件不可用，请重新选择。'),{status:422});
        const item=await uploadOne(blob,did,()=>{},r.owner.box,r.owner.actor,f.id);
        syncingUpload=false;
        const latest=readRecord(key);if(!latest||latest.terminal)return;
        callClearFailure('upload');
        r=patchRecord(key,{files:latest.files.map(x=>x.id===f.id?item:x)});
        if(r?.key===replyRecord?.key&&composerState){composerState.uploads=r.files;renderComposer()}
        if(r?.key===writeRecord?.key&&write){write.files=r.files;renderWrite()}
        await fileStorage('delete',f.id);
      }
      r=readRecord(key);if(!journalEligible(r))return;
      if(r.files.some(f=>f.local)){scheduleRecord(key);return}
      const payload={...r.fields,...r.signature,revision:r.draft.revision,thread_revision:r.draft.thread_revision,
        body_mode:'reply',upload_ids:r.files.map(f=>f.id),tracking:!!r.tracking,reviewed_preview_id:r.previewId};
      const path='/review/drafts/'+encodeURIComponent(did);
      let v;
      try{v=await call(path,'PUT',payload)}
      catch(error){
        if(error.status!==409||!error.message.includes('草稿已修改'))throw error;
        // A previous acknowledgement can be lost after Gmail commits. Accept
        // only an exact readback, never advance the base on unrelated edits.
        const live=await call(path,'GET');
        if(live.stale||live.id!==did||live.thread_revision!==r.draft.thread_revision||
            draftText(live)!==r.fields.body||copyFields.some(k=>!sameAddresses(live[k],r.fields[k]))||
            kind==='write'&&(!sameAddresses(live.to,r.fields.to)||live.subject!==r.fields.subject))throw error;
        const options=await call(path+'/composer','GET');
        if(!!options.tracking!==!!r.tracking||
           JSON.stringify(options.uploads.map(f=>f.id))!==JSON.stringify(payload.upload_ids))throw error;
        v=live;
      }
      if(!v.revision||v.id!==did||r.resource[0]==='reply'&&(v.thread_id!==r.resource[1]||latestMessageId(v)!==r.resource[2])||
          copyFields.some(k=>!sameAddresses(v[k],r.fields[k])))throw Object.assign(Error('草稿回读不一致，请核对。'),{status:409});
      // A failed cleanup must never retry a committed Gmail edit with its old revision.
      if(r.shadowSlot&&r.shadowEdit)void call('/review/working-text/'+r.shadowSlot+'?edit='+encodeURIComponent(r.shadowEdit),'DELETE').catch(()=>{});
      const latest=readRecord(key);if(!latest||latest.terminal)return;
      if(kind==='reply'&&v.id&&v.revision){
        const prevMarker=readSyncedMarker(key);
        const prevRevisions=prevMarker?.draftId===v.id?[...(prevMarker.prevRevisions||[])]:[];
        if(r.draft?.revision&&r.draft.revision!==v.revision&&!prevRevisions.includes(r.draft.revision))
          prevRevisions.push(r.draft.revision);
        writeSyncedMarker(key,{editId:r.editId,draftId:v.id,revision:v.revision,prevRevisions:prevRevisions.slice(-20),updated:Date.now(),resource:r.resource});
      }
      // A visible-row refresh can freeze this view while the PUT is in flight.
      if(isStaleReplyKey(key)){updateSend();return}
      if(latest.paused)return;
      const pending=latest.editId!==r.editId;
      const updated=patchRecord(key,{draft:{id:v.id,revision:v.revision,thread_revision:v.thread_revision},pending,shadowEdit:null,shadowSlot:null,retryAt:0,failures:0,message:''});
      if(!pending)callClearFailure('save');
      if(key===replyRecord?.key&&selected){
        if(selected.localReply&&!pending){showDraft(v)}
        else if(selected.id===did){
          const previous=selected;selected={...v,...Object.fromEntries(['internal_summary','evidence','learning_references','rag_status','attachment_readings'].filter(k=>!Object.hasOwn(v,k)).map(k=>[k,previous[k]]))};composerBaseline=JSON.stringify({ids:r.files.map(f=>f.id),tracking:!!r.tracking});
          for(const k of copyFields)copyBase[k]=v[k]||'';
          if(!pending){editedCopies.clear();detailCache.set('drafts:'+v.thread_id,selected)}
        }
        updateSend();noteRecord(updated);
      }
      if(key===writeRecord?.key&&write){write.draft=v;if(!pending)write.saved=writeKey();renderWrite();noteRecord(updated)}
      if(pending)scheduleRecord(key);
      else if(kind==='reply'){
        localStorage.removeItem(key);
        if(key===replyRecord?.key)replyRecord=null;
      }
    }catch(e){
      const existing=readRecord(key);
      if(!existing||existing.terminal||existing.paused)return;
      if(isStaleReplyKey(key)){updateSend();return}
      const stop=[401,403,404,409,410].includes(e.status)&&!String(e.message).includes('该资源正在处理中'),invalid=e.status===422||e.status===413;
      if(syncingUpload)callReportFailure(e,'上传附件失败',{actionKey:'upload'});
      if(e.status===422&&r.draft&&!r.shadowAttempt&&r.invalidEdit!==r.editId){
        patchRecord(key,{invalidEdit:r.editId,retryAt:0});scheduleRecord(key,0);return;
      }
      const failures=(r.failures||0)+1,delay=Math.min(120000,2000*2**Math.min(failures,6));
      const retryAt=Math.max(Date.now()+delay,e.retryAt||0);
      const current=patchRecord(key,{paused:stop,failures,retryAt:stop||invalid?0:retryAt,
        message:'已保存到本机 · '+(stop||invalid?e.message:'待同步，将自动重试')});
      noteRecord(current);
      if(!syncingUpload&&current){
        if(manual)callReportFailure(e,'保存草稿失败',{actionKey:'save'});
        else if(stop||invalid)callReportFailure(e,'自动保存草稿失败',{actionKey:'save'});
      }
      if(!stop&&!invalid&&current)scheduleRecord(key,retryAt-Date.now());
    }
  };
  const job=(navigator.locks?navigator.locks.request(key,run):run()).finally(()=>activeSync.delete(key));
  activeSync.set(key,job);return job;
}
// Files stay in origin-private IndexedDB until the server acknowledges the exact upload.
let filesDB;
function fileStorage(op,key,file){
  filesDB??=new Promise((resolve,reject)=>{
    const request=indexedDB.open('ikarao-draft-files-v1',1);
    request.onupgradeneeded=()=>request.result.createObjectStore('files');
    request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error);
  }).catch(e=>{filesDB=null;throw e});
  return filesDB.then(db=>new Promise((resolve,reject)=>{
    const tx=db.transaction('files',op==='get'?'readonly':'readwrite'),store=tx.objectStore('files');
    const req=op==='put'?store.put(file,key):store[op](key);
    tx.oncomplete=()=>resolve(req.result);tx.onabort=()=>reject(tx.error);tx.onerror=()=>reject(tx.error);
  }));
}
function uploadFailure(message,error=Error(message)){
  notify(message);
  callReportFailure(error,'上传附件失败',{actionKey:'upload'});
}
async function queueFiles(kind,files){
  const target=kind==='write'?write:composerState;if(!target)return;
  const existing=kind==='write'?target.files:target.uploads;
  if(existing.length+files.length>20||[...existing,...files].reduce((s,f)=>s+f.size,0)>50*1048576)return uploadFailure('每封最多 20 个附件，合计不超过 50 MB。');
  fileTransactions++;updateSend();if(write)renderWrite();
  try{
    for(const file of files){
      const id=requestUUID();await fileStorage('put',id,file);
      existing.push({id,local:true,filename:file.name,size:file.size});
    }
    if(kind==='write')renderWrite();else renderComposer();
    if(!captureRecord(kind))uploadFailure('附件未保存，请保留原文件并重新选择。');
  }catch(e){recordFailure(kind);uploadFailure('附件未保存，请保留原文件并重新选择。',e)}
  finally{fileTransactions--;updateSend();if(write)renderWrite()}
}

const originalClean=cleanToLeave, originalOpenRow=openRow, originalLoad=load;
const originalSave=save, originalModal=modal, originalShowRecord=showRecord;
const originalShowThread=showThread;
const copyFields=['cc','bcc'];
const copyLabels={cc:'抄送',bcc:'密送'};
// A Gmail display name may contain a quoted comma. Keep the original header
// intact unless the agent actually edits that field.
function addressParts(value){
  return (String(value||'').match(/(?:"(?:\\.|[^"\\])*"|[^,"])+/g)||[]).map(s=>s.trim()).filter(Boolean);
}
function sameAddresses(a,b,foldCase=false){
  // Gmail can normalize the display-name spelling. The mailbox in each
  // position of each role is what controls delivery; the preview shows its full header.
  const mailboxes=value=>addressParts(value).map(part=>{
    const address=part.match(/<([^<>]+)>$/)?.[1].trim()||part;
    return foldCase?address.toLowerCase():address;
  });
  return JSON.stringify(mailboxes(a))===JSON.stringify(mailboxes(b));
}
const replyCopies=()=>({cc:$('cc').value.trim(),bcc:$('bcc').value.trim()});
let copyOwner=null,copyBase={cc:'',bcc:''},copiesExpanded=false;
const editedCopies=new Set();
const copyChanges=()=>Object.fromEntries(copyFields.filter(k=>$(k).value.trim()!==copyBase[k]).map(k=>[k,$(k).value.trim()]));
const copiesDirty=()=>copyFields.some(k=>$(k).value.trim()!==copyBase[k]);
function copyLabel(k,value){
  const n=addressParts(value).length;return copyLabels[k]+(n?' '+n:'');
}
function renderReplyCopies(){
  $('reply-copies').textContent=copyFields.map(k=>copyLabel(k,$(k).value)).join(' · ');
  $('reply-copies').setAttribute('aria-expanded',String(copiesExpanded));
  for(const k of copyFields)$(k+'-row').classList.toggle('hidden',!copiesExpanded);
}
function clearReplyCopies(){
  copyOwner=null;copyBase={cc:'',bcc:''};editedCopies.clear();
  for(const k of copyFields)$(k).value='';
  copiesExpanded=false;renderReplyCopies();$('reply-options').open=false;
}
function bindCopies(view){
  const key=JSON.stringify([status.user?.id,inbox?.id||status.mailbox,view.thread_id,latestMessageId(view)||view.id,tab]);
  if(copyOwner!==key){editedCopies.clear();copiesExpanded=false;$('reply-options').open=false}
  copyOwner=key;
  for(const k of copyFields){
    copyBase[k]=(view[k]||'').trim();
    if(!editedCopies.has(k))$(k).value=copyBase[k];
  }
  renderReplyCopies();
}
$('reply-copies').onclick=()=>{copiesExpanded=!copiesExpanded;renderReplyCopies();if(copiesExpanded)$('cc').focus()};
for(const k of copyFields)$(k).oninput=()=>{editedCopies.add(k);renderReplyCopies();markChanged();captureRecord('reply')};
window.addEventListener('click',event=>{
  const panel=$('reply-options');
  if(panel.open&&!panel.contains(event.target))panel.open=false;
});
window.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&$('reply-options').open){$('reply-options').open=false;$('options-toggle').focus()}
});
// A final click consumes exactly one reviewed snapshot, even on transport failure.
const delivery=new Map();
const draftKey=view=>JSON.stringify([status.mailbox,status.user?.id,view?.thread_id,view?.id]);
const deliveryLocked=()=>['sending','unknown','sent'].includes(delivery.get(draftKey(selected)));
const deliveryText={sending:'正在核对发送结果，请勿重复发送。',unknown:'发送结果未确认，请先核对已发送记录。',sent:'此草稿已发送，请勿重复发送。',
  expired:'预览已过期，请重新审核。',changed:'草稿或对话已变化，请核对最新版本。',blocked:'发送前已停止，当前编辑已保留。',forbidden:'请使用当前账号重新预览。'};
function flagDisposition(error,view){
  if(error.replyState!=='no_reply'||!view||selected!==view)return;
  view.stale=true;view.noReplyConflict=true;
  detailCache.delete('drafts:'+view.thread_id);stopPresence();cancelSkip();updateSend();
}
function renderDelivery(){
  const state=delivery.get(draftKey(selected)),locked=deliveryLocked();
  $('delivery-state').textContent=selected?.listConflict?'会话已更新，当前编辑已保留。请核对最新来信。':selected?.noReplyConflict?'此来信已标为不回复，当前编辑保留。可在历史邮件撤销。':deliveryText[state]||'';
  $('delivery-state').classList.toggle('hidden',!$('delivery-state').textContent);
  $('send').classList.toggle('hidden',locked);
  $('verify-send').classList.toggle('hidden',!locked||state==='sent');
  $('verify-send').disabled=busy;
}
$('verify-send').onclick=async()=>{
  if(busy||!selected||!deliveryLocked())return;
  const key=draftKey(selected);setBusy(true);
  try{
    const {state}=await api('/review/drafts/'+encodeURIComponent(selected.id)+'/send-status');
    // Missing receipts, idle and an unrelated ready preview do not prove non-delivery.
    if(['sent','blocked','unknown','sending'].includes(state)){delivery.set(key,state);terminalRecord(replyRecord,state)}
    else notify('暂时无法确认，请核对 Gmail 已发送记录。');
    if(state==='sent'){callClearFailure('send');callClearModalError()}
  }catch(e){notify(e.message)}finally{setBusy(false)}
};
function samePreview(context){
  return (!isUnified()||boxEqual(context.box,replyBinding)&&boxEqual(replyBinding,inbox))&&currentBox()&&context.boxRevision===inbox?.revision&&selected===context.view&&draftKey(selected)===context.key&&context.revision===selected.revision&&
    copyFields.every(k=>context.copies[k]===$(k).value.trim())&&context.threadRevision===selected.thread_revision&&context.body===$('editor').value&&context.files===fingerprint();
}
confirmReviewedSend=async()=>{
  const preview=approval;
  if(!preview?.context||!$('confirmation').open||busy||!$('approved').checked)return;
  approval=null;$('approved').checked=false;$('final-send').disabled=true;
  const {key,view}=preview.context;
  const stop=message=>{$('confirmation').close();notify(message)};
  if(deliveryLocked()||savePromise||!samePreview(preview.context)||view.stale)return stop('内容已变更，请重新预览。');
  if(demo)return stop('演示完成，没有发送真实邮件。');
  if(!preview.token)return stop('预览无效，请重新审核。');
  callClearModalError();
  $('confirm-progress')?.classList?.remove?.('hidden');
  const cancelBtn=$('cancel');if(cancelBtn)cancelBtn.disabled=true;
  $('approved').disabled=true;
  let outcome;
  try{
    await callButtonLoading('final-send','发送中…',async()=>{
      if(!replyRecord)captureRecord('reply');
      if(view.storedReview&&replyRecord)
        patchRecord(replyRecord.key,{draft:{id:view.id,revision:preview.draft.revision,thread_revision:preview.draft.thread_revision}});
      terminalRecord(replyRecord,'sending');delivery.set(key,'sending');setBusy(true);
      outcome=await featureRequest('/review/drafts/'+encodeURIComponent(view.id)+'/send','POST',{token:preview.token,confirmed:true});
      if(outcome?.status!=='sent')throw Error(deliveryText.unknown);
      delivery.set(key,'sent');
      callClearModalError();callClearFailure('send');
      $('confirmation').close();
    });
  }catch(e){
    flagDisposition(e,view);delivery.set(key,Object.hasOwn(deliveryText,e.sendState)?e.sendState:e.replyState==='no_reply'?'blocked':'unknown');
    // The preview is consumed. Keep the failure visible beside the delivery status.
    $('confirmation').close();
    notify(e.message);
    callReportFailure(e,'发送邮件失败',{targetModal:Boolean($('confirmation')?.open),actionKey:'send'});
  }finally{
    $('confirm-progress')?.classList?.add?.('hidden');
    if(cancelBtn)cancelBtn.disabled=false;
    $('approved').disabled=false;setBusy(false);
  }
  if(outcome?.status==='sent')terminalRecord(replyRecord,'sent');
  else if(['blocked','changed','expired','forbidden'].includes(delivery.get(key))){
    terminalRecord(replyRecord,delivery.get(key));
    updateSend();
  }
  if(outcome?.status==='sent'&&draftKey(selected)===key){
    detailCache.delete('drafts:'+view.thread_id);detailCache.delete('saved-snapshot:'+view.thread_id);
    selected=null;notify(outcome.warning||'邮件已发送，历史记录已保存。');await changeTab('mail');
  }
};
dirty=()=>!!selected&&editable()&&(copiesDirty()||(selected.localReply?!!selected.localEdited||$('editor').value!==selected.body:!selected.preparing&&!!selected.revision&&($('editor').value!==(draftText(selected))||featureDirty()||selected.saved===false&&selected.legacy_machine_placeholder===true)));
let removing=false,skipTarget=null,skipTimer,presence=null,composerFailed=false;
const editingProfile=()=>customerEditing&&productEditBase&&customerKeys.some(k=>$('customer-'+k).value!==productEditBase.values[k]);
protectEditor=()=>dirty()||!!savePromise||uploading||removing||!!bindingDraft||customerSaving||editingProfile();
window.addEventListener('beforeunload',event=>{
  if(storageFailures.size||fileTransactions||uploading||removing||editingProfile()||customerSaving){event.preventDefault();event.returnValue=''}
});
function stopPresence(){
  const old=presence;presence=null;$('colleague').classList.add('hidden');
  if(!old)return;
  clearTimeout(old.timer);
  void api(old.path,'PUT',{release:true},old.box).catch(()=>{});
}
function watchPresence(view){
  const mid=latestMessageId(view);
  if(demo||!mid||view.fromList||!pendingThreadId||view.thread_id!==pendingThreadId||view.disposition?.active||view.reply_state==='notice')return;
  const path='/review/threads/'+encodeURIComponent(view.thread_id)+'/messages/'+encodeURIComponent(mid)+'/presence';
  if(presence?.path===path)return;
  stopPresence();
  const record=presence={path,box:inbox};
  async function renew(){
    if(presence!==record)return;
    try{
      if(!document.hidden){
        const value=await api(path,'PUT',{release:false},record.box);
        if(presence===record)$('colleague').classList.toggle('hidden',!value.busy);
      }
    }catch{if(presence===record)$('colleague').classList.add('hidden')}
    if(presence===record)record.timer=setTimeout(renew,30000);
  }
  void renew();
}
function cancelSkip(){
  clearTimeout(skipTimer);skipTarget=null;$('skip-reply').textContent='不回复';$('cancel-skip').classList.add('hidden');
}
$('cancel-skip').onclick=cancelSkip;
const needsVerification=()=>!!(selected?.verifying||selected?.localReply&&selected.savedSnapshot&&!selected.storedReview&&!savedAlternative);
const editorLocked=()=>busy||needsVerification()||uploading||removing||!!savePromise||!!dispositionBusy||deliveryLocked()||!!selected?.stale;
function originalReady(target){
  return currentOriginal(target)&&!!target.detail&&!target.conflict&&
    selected?.thread_id===target.thread_id&&latestMessageId(selected)===target.message_id&&!selected.stale;
}
updateSend=()=>{
  originalUpdateSend();renderDelivery();renderPersonalTail();
  $('editor').readOnly=busy||!!selected?.verifying||!!selected?.stale;
  if(selected?.stale&&replyRecord&&!replyRecord.paused&&!replyRecord.terminal){
    clearTimeout(journalTimers.get(replyRecord.key));
    try{patchRecord(replyRecord.key,{paused:true,retryAt:0})}catch{recordFailure('reply')}
  }
  if(mailboxDirectory&&(automation.health?.ai_paused||automation.last_status==='failed'||automation.last_failed>0||automation.enabled&&!automation.ready))renderOperational();
  $('verify-draft').classList.toggle('hidden',!selected?.verificationError);
  $('verify-draft').disabled=busy||!!selected?.verificationBusy;
  for(const k of copyFields)$(k).disabled=!selected||selected.localReply&&!latestMessageId(selected)||!!selected.stale||busy||!!selected.verifying||!!savePromise||deliveryLocked()||!!dispositionBusy;
  const otherWait=fileTransactions||!currentBox()||personalMode&&!signatureReady()||uploading||removing||composerLoading||dispositionBusy||deliveryLocked()||composerFailed||!!selected?.stale;
  const waiting=otherWait||needsVerification();
  if(!demo)$('save').classList.add('hidden');
  const editableDraft=editable()&&selected?.revision&&!selected.preparing;
  const hasBody=hasReplyContent($('editor').value);
  const local=!!selected?.localReply&&hasBody;
  $('save').disabled=busy||bindingDraft||!!savePromise||waiting||(!local&&!dirty())||!hasBody;
  $('send').disabled=!!routeBlock(selected)||busy||bindingDraft||!!savePromise||waiting||(!editableDraft&&!local)||!hasBody||(!demo&&!status.send_enabled);
  $('send').disabled||=!!(replyRecord?.paused||replyRecord?.terminal||composerState?.uploads.some(f=>f.local));
  $('send').title='预览当前正文和附件，确认后发送';
  const toolDraft=editableDraft||!!selected?.storedReview;
  $('rewrite').disabled=busy||waiting||bindingDraft||rewritePending||!!savePromise||!toolDraft;
  $('language-rewrite').disabled=$('rewrite').disabled;
  $('add-upload').disabled=busy||waiting||bindingDraft||!!savePromise||!toolDraft;
  for(const b of document.querySelectorAll('[data-upload-remove],[data-restore-upload]'))b.disabled=editorLocked();
  $('track-mail').disabled=busy||waiting||!editableDraft;
  $('supplement-reply').classList.toggle('hidden',tab!=='mail'||!selected||selected.reply_state==='notice'||!!selected.revision||!!selected.localReply);
  $('supplement-reply').disabled=busy||waiting;
  const canSkip=!demo&&!!selected&&selected.thread_id===pendingThreadId&&!!latestMessageId(selected)&&!selected.manual_supplement;
  $('skip-reply').classList.toggle('hidden',!canSkip);
  $('skip-reply').disabled=!canSkip||!originalReady(pendingOriginal)||editorLocked()||bindingDraft;
  for(const button of document.querySelectorAll('[data-restore-reply],.undo-disposition'))button.disabled=dispositionBusy;
};
cleanToLeave=async(waitForSave=true)=>{
  if(fileTransactions||storageFailures.has('reply')||uploading||removing||dispositionBusy)return false;
  const result=await originalClean(waitForSave);
  if(!result)return false;
  clearReplyCopies();
  stopPresence();cancelSkip();composerFailed=false;
  if($('opening-conflict').open)$('opening-conflict').close();
  if($('attachment-dialog').open)closeAttachment();else ++previewVersion;
  rewriteSnapshot=null;rewriteResult=null;rewritePending=false;$('view-rewrite').classList.add('hidden');
  bindingDraft=false;composerState=null;composerServerState=null;composerBaseline='';composerLoading=false;
  $('upload-list').innerHTML='';
  return result;
};
function clearDraftDetails(){
  resetPriorityPanel();
  feedbackState=null;
  if($('reply-feedback').open)$('reply-feedback').close();
  $('draft-info').replaceChildren();
  $('draft-info').classList.add('hidden');
  $('note-box').classList.add('hidden');
  $('details-history').replaceChildren();
}
function emptyQueueSelection(){
  stopThreadSummary();
  clearReplyCopies();clearDraftDetails();
  ++opening;selected=null;pendingThreadId='';savedAlternative=null;
  resetCustomer();$('editor').value='';$('recipient').textContent='';$('reply-subject').textContent='';
  $('board').classList.remove('mobile-open','mobile-thread');
  document.querySelector('.compose').classList.add('reply-empty');
  for(const id of ['record-panel','mail-panel','note-box','draft-info','drafting-indicator','compare-existing'])$(id).classList.add('hidden');
  $('thread-subject').textContent='选择左侧邮件';$('thread-messages').textContent='';updateSend();
}
function dispositionConfirmation(decision){
  notify(decision.active?'已标记为不回复':'已撤销不回复标记');
  if(!decision.active)return;
  const undo=document.createElement('button');undo.className='undo-disposition';undo.type='button';undo.textContent='撤销';
  undo.onclick=()=>changeDisposition(decision,'undo');$('toast').appendChild(undo);
}
async function changeDisposition(target,action){
  if(dispositionBusy||busy||uploading||removing||savePromise||bindingDraft)return;
  const {thread_id:thread,message_id:message}=target;
  const box=target.originalBox||inbox;
  if(isUnified()&&!liveBox(box))return notify('原邮箱不可用，请刷新后核对。');
  if(!thread||!message)return;
  const epoch=opening,originalTab=tab,mark=action==='no_reply';
  if(mark&&!originalReady(target))return;
  const mutation={};dispositionBusy=mutation;updateSend();
  try{
    const payload={action};if(Number.isInteger(target.revision))payload.revision=target.revision;
    const url='/review/threads/'+encodeURIComponent(thread)+'/messages/'+encodeURIComponent(message)+'/disposition';
    const {disposition}=await api(url,'PUT',payload,box);
    if(disposition?.thread_id!==thread||disposition.message_id!==message||!!disposition.active!==mark)throw Error('来信处置状态未能核实，请刷新列表');
    ++listVersion;
    const sameView=(!isUnified()||boxEqual(box,inbox))&&opening===epoch&&selected?.thread_id===thread&&latestMessageId(selected)===message;
    const affected=row=>!isUnified()||row.mailbox_id===box.id;
    const before=visibleRows(),at=before.findIndex(row=>affected(row)&&(row.thread_id||row.id)===thread&&row.latest_customer_message_id===message);
    const remove=(mark&&tab==='drafts')||(!mark&&tab==='archive'&&archiveFilter==='no_reply');
    if(remove){
      const oldLength=rows.length;
      rows=rows.filter(row=>!affected(row)||(row.thread_id||row.id)!==thread||row.latest_customer_message_id!==message);
      mailboxTotal=Math.max(0,mailboxTotal-(oldLength-rows.length));
    }else{
      for(const row of rows){
        if(affected(row)&&(row.thread_id||row.id)===thread&&row.latest_customer_message_id===message)row.disposition=disposition;
      }
    }
    detailCache.delete('drafts:'+thread);detailCache.delete('saved-snapshot:'+thread);
    dispositionBusy=false;
    if(sameView&&mark){stopPresence();rewriteSnapshot=null;rewritePending=false;rewriteResult=null;approval=null}
    if(sameView&&mark&&tab==='archive'){
      ++opening;showNoReply(selected,disposition);
    }else if(sameView&&(remove||!mark)){
      const remaining=visibleRows(),adjacent=remove&&remaining[Math.min(Math.max(at,0),remaining.length-1)];
      emptyQueueSelection();if(adjacent)void openRow(adjacent.thread_id||adjacent.id,adjacent);
    }
    updateSend();
    renderList();showListProgress(mailboxTotal);dispositionConfirmation({...disposition,originalBox:box});
    const emptyEpoch=opening;
    await load(false,false,true);
    if(!selected&&opening===emptyEpoch&&tab===originalTab&&tab==='drafts'){
      const first=visibleRows()[0];if(first)void openRow(first.thread_id||first.id,first);
    }
  }catch(e){
    if(mark&&blockOriginal(target,e.replyState)){
      cancelSkip();paintThreadMessages(selected);notify(originalConflictText[e.replyState]);
      void load(false,false,true);
    }else notify((mark?'标记失败：':'恢复失败：')+e.message);
  }
  finally{if(dispositionBusy===mutation)dispositionBusy=false;updateSend()}
}
$('skip-reply').onclick=()=>{
  if(!originalReady(pendingOriginal)||editorLocked()||bindingDraft)return;
  if(skipTarget!==pendingOriginal){
    cancelSkip();skipTarget=pendingOriginal;
    $('skip-reply').textContent='确认不回复';$('cancel-skip').classList.remove('hidden');
    skipTimer=setTimeout(cancelSkip,10000);return;
  }
  const target=skipTarget;cancelSkip();void changeDisposition(target,'no_reply');
};
$('record-panel').addEventListener('click',event=>{
  if(event.target.closest('[data-restore-reply]')&&selected?.disposition?.active)void changeDisposition(selected.disposition,'undo');
});
function renderComposer(){
  const value=composerState;if(!value)return;
  $('track-mail').checked=value.tracking;
  $('upload-list').innerHTML=value.uploads.map(r=>'<span class="upload-chip"><button type="button" data-upload-preview="'+esc(r.id)+'" title="预览">'+esc(r.filename)+' · '+(r.size/1048576).toFixed(1)+' MB</button><button type="button" data-upload-remove="'+esc(r.id)+'" aria-label="移除 '+esc(r.filename)+'">×</button></span>').join('');
  document.querySelectorAll('[data-upload-remove]').forEach(b=>b.onclick=async()=>{
    if(editorLocked()||composerState!==value)return;
    const id=b.dataset.uploadRemove;removing=true;updateSend();
    try{
      if(value.uploads.find(f=>f.id===id)?.local)await fileStorage('delete',id);
      else void api('/review/uploads/'+encodeURIComponent(id),'DELETE',undefined,inbox,status.user?.id).catch(()=>{});
      if(composerState===value){value.uploads=value.uploads.filter(r=>r.id!==id);renderComposer();captureRecord('reply')}
    }catch(e){notify(e.message)}finally{removing=false;updateSend()}
  });
  document.querySelectorAll('[data-upload-preview]').forEach(b=>b.onclick=()=>openAttachment('upload',b.dataset.uploadPreview,0,b));
  markChanged();
}
async function stagedFiles(view,state,staged){
  const region=$('staged-files');
  try{
    const value=Array.isArray(staged)?{items:staged}:await api('/review/drafts/'+encodeURIComponent(view.id)+'/staged-uploads');
    if(composerState!==state||selected?.id!==view.id)return;
    const items=(value.items||[]).filter(item=>!state.uploads.some(u=>u.id===item.id));
    region.innerHTML=items.map(item=>'<button type="button" class="button subtle" data-restore-upload="'+esc(item.id)+'">恢复暂存 · '+esc(item.filename)+'</button>').join('');
    region.classList.toggle('hidden',!items.length);
    region.querySelectorAll('[data-restore-upload]').forEach(button=>button.onclick=()=>{
      if(composerState!==state||editorLocked())return;
      const item=items.find(i=>i.id===button.dataset.restoreUpload);
      if(!item||state.uploads.some(u=>u.id===item.id))return;
      if(state.uploads.length>=20||state.uploads.reduce((sum,u)=>sum+u.size,item.size)>50*1048576)return uploadFailure('每封最多 20 个附件，合计不超过 50 MB。');
      state.uploads.push(item);captureRecord('reply');button.remove();region.classList.toggle('hidden',!region.childElementCount);renderComposer();
    });
    updateSend();
  }catch{if(composerState===state)$('upload-status').textContent='暂存附件暂时无法读取，可重新打开核对。'}
}
function markChanged(){
  count();updateSend();
  if(replyRecord)noteRecord(replyRecord);
  else $('save-state').textContent=dirty()?'待同步':'已保存';
}
showDraft=function(view){
  const verifiedComposer=view.verifiedComposer;
  delete view.verifiedComposer;
  composerFailed=false;$('staged-files').innerHTML='';$('staged-files').classList.add('hidden');$('upload-status').textContent='';
  composerState=null;composerServerState=null;composerBaseline='';replyRecord=null;bindCopies(view);originalShowDraft(view);restoreReply(view);
  $('compose-title').textContent=view.manual_supplement?'补充回复':'回复草稿';
  document.querySelector('.rewrite-tools').classList.toggle('hidden',!!view.manual_supplement);
  if(view.localReply){
    composerTask=null;composerLoading=false;$('save-state').textContent=view.savedSnapshot?'已保存草稿 · 正在核对版本':'';noteRecord(replyRecord);
    $('upload-list').innerHTML='';$('track-mail').checked=false;
    return;
  }
  if(demo)return;
  const id=view.id;composerLoading=true;updateSend();
  const composerRead=verifiedComposer?Promise.resolve(verifiedComposer):api('/review/drafts/'+encodeURIComponent(id)+'/composer');
  composerTask=composerRead.then(value=>{
    if(selected!==view)return;
    const saved={ids:value.uploads.map(r=>r.id),tracking:!!value.tracking};
    composerServerState={uploads:value.uploads.map(u=>({...u})),tracking:!!value.tracking};
    composerState={uploads:value.uploads.map(u=>({...u})),tracking:!!value.tracking};
    composerBaseline=JSON.stringify(saved);
    restoreReply(view);renderComposer();void stagedFiles(view,composerState,value.staged_uploads);
  }).catch(e=>{if(selected===view){composerFailed=true;$('upload-status').textContent='附件与追踪选项读取失败，请重新打开邮件。';notify(e.message)}})
    .finally(()=>{if(selected===view){composerLoading=false;updateSend()}});
};
$('track-mail').onchange=()=>{if(composerState){composerState.tracking=$('track-mail').checked;markChanged();captureRecord('reply')}};
save=async function(){
  return callButtonLoading('save','',async()=>{
    try{
      if(demo)return await originalSave();
      if(dirty()&&(!replyRecord?.pending||replyRecord.fields.body!==$('editor').value)&&!captureRecord('reply')){
        const e=Error(storageFailures.has('reply')?$('save-state').textContent:'当前草稿无法保存，请核对后重试。');
        callReportFailure(e,'保存草稿失败',{actionKey:'save'});return false;
      }
      if(replyRecord?.pending)await syncRecord(replyRecord.key,true);
      const saved=!replyRecord?.pending&&!storageFailures.has('reply');
      if(saved)callClearFailure('save');
      return saved;
    }catch(e){
      $('save-state').textContent='保存失败：'+e.message;
      $('save-state').classList.add('error');
      callReportFailure(e,'保存草稿失败',{actionKey:'save'});return false;
    }
  });
};
modal=function(view){
  originalModal({...view,body:personalMode?view.reply_body??view.body:view.body});
  const warning=$('confirm-language-warning');
  warning.classList.toggle('hidden',view.language_mismatch!==true);
  warning.textContent=view.language_mismatch===true?languageNotice(view,'待发送正文')+'，请核对后再确认。':'';
  const names=(view.attachments||[]).map(a=>a.filename);
  $('confirm-files').textContent=names.join('、')||'无普通附件';
  $('confirm-files-row').classList.toggle('hidden',!names.length);
};
prepareSend=async function(){
  return callButtonLoading('send','核验预览中…',async()=>{
    try{await prepareReplyPreview()}
    catch(e){notify(e.message);callReportFailure(e,'预览发送失败',{actionKey:'send'})}
  });
};
async function prepareReplyPreview(){
  if(replyRecord?.terminal||replyRecord?.paused||composerState?.uploads.some(f=>f.local))return notify('本机草稿或附件尚未核实，请先核对同步状态。');
  if(replyRecord&&activeSync.has(replyRecord.key)){const previous=replyRecord.key;await activeSync.get(previous);if(previous!==resourceKey(journalOwner(),replyResource()))return}
  if(routeBlock(selected)||personalMode&&!signatureReady()||editorLocked()||composerFailed||$('confirmation').open)return;
  if(selected?.localReply&&!selected.storedReview)return bindLocalReply('preview');
  if(!(selected?.revision||selected?.storedReview)||busy||uploading||composerLoading||savePromise||!hasReplyContent($('editor').value))return;
  const current=selected;
  const changes=copyChanges();
  const version=current.storedReview?{stored_review:current.storedReview}:{revision:current.revision,thread_revision:current.thread_revision};
  const snapshot={...signatureRevision(),...changes,...version,reviewed_preview_id:current.reviewed_preview_id,body:$('editor').value,body_mode:'reply'};
  if(composerState)Object.assign(snapshot,{upload_ids:composerState.uploads.map(r=>r.id),tracking:composerState.tracking});
  const context={view:current,box:inbox,boxRevision:inbox?.revision,key:draftKey(current),revision:current.revision,threadRevision:current.thread_revision,body:snapshot.body,files:fingerprint(),copies:replyCopies()};
  approval=null;setBusy(true);
  try{
    const value=demo?{draft:{...current,...context.copies,body:snapshot.body}}:await featureRequest('/review/drafts/'+encodeURIComponent(current.id)+'/prepare-send','POST',snapshot);
    if(!samePreview(context)||current.stale||value.draft?.id!==current.id||value.draft?.thread_id!==current.thread_id||
        (value.mailbox&&status.mailbox&&value.mailbox!==status.mailbox))throw Error('草稿已变化，请重新预览。');
    if(value.status==='draft_changed'){
      if(value.composer)value.draft.verifiedComposer=value.composer;
      savedAlternative=value.draft;$('compare-existing').classList.remove('hidden');openDraftChoice();return;
    }
    if(!sameAddresses(value.draft.to,current.to,!!current.storedReview)||
        copyFields.some(k=>!sameAddresses(value.draft[k],context.copies[k],!!current.storedReview)))
      throw Error('审核收件人与当前编辑不一致，请重新核对。');
    delivery.delete(context.key);approval={...value,context};modal(value.draft);callClearFailure('send');
  }catch(e){
    flagDisposition(e,current);if(Object.hasOwn(deliveryText,e.sendState))delivery.set(context.key,e.sendState);
    throw e;
  }finally{setBusy(false)}
}
$('send').onclick=prepareSend;
function openDraftChoice(action=''){
  if(!savedAlternative||savedAlternative.thread_id!==selected?.thread_id)return;
  openingCompareEditId = replyRecord?.editId || null;
  conflictAction=action;
  const currentBody=replyRecord?.paused
    ?(recordHasField(replyRecord,'body')?(replyRecord.fields?.body??''):draftText(savedAlternative))
    :$('editor').value;
  const currentEnvelope={to:selected.to,...replyCopies()};
  const addressFields={to:'收件人',cc:'抄送',bcc:'密送'};
  const changed=Object.keys(addressFields).filter(k=>!sameAddresses(currentEnvelope[k],savedAlternative[k],true));
  const showAddresses=(view,body)=>changed.length
    ?changed.map(k=>addressFields[k]+' '+(view[k]||'—')).join('\n')+'\n\n'+body:body;
  $('opening-edited').textContent=showAddresses(currentEnvelope,currentBody);
  $('opening-saved').textContent=showAddresses(savedAlternative,draftText(savedAlternative));
  if(!$('opening-conflict').open)$('opening-conflict').showModal();
}
async function useBoundDraft(draft,body,action){
  savedAlternative=null;$('compare-existing').classList.add('hidden');
  const request=++opening;showDraft(draft);$('editor').value=body;seedHandwrittenSignature=false;markChanged();
  await composerTask;
  if(request!==opening||selected!==draft)return false;
  if(!composerState){$('save-state').textContent='回复选项尚未载入，请重新打开核对。';return false}
  if(action==='save')return save();
  if(action==='preview')return prepareSend();
  return true;
}
async function bindStoredTools(){
  if(bindingDraft||editorLocked()||!selected?.storedReview)return false;
  const current=selected,request=opening,stored=current.storedReview;
  const binding={};bindingDraft=binding;updateSend();
  try{
    const result=await featureRequest('/review/threads/'+encodeURIComponent(stored.thread_id)+
      '/verified-draft?message_id='+encodeURIComponent(stored.message_id));
    if(request!==opening||selected!==current)return false;
    const live=result.draft;
    if(result.status!=='ready'||!live?.revision||live.id!==current.id||live.thread_id!==current.thread_id||
        live.stale||latestMessageId(live)!==stored.message_id)
      throw Error('草稿或来信已变化，请重新打开。当前编辑已保留。');
    if(result.composer)live.verifiedComposer=result.composer;
    if(!sameStoredText(draftText(live),current.body)||
        ['to',...copyFields].some(k=>!sameAddresses(live[k],current[k],true))){
      savedAlternative=live;$('compare-existing').classList.remove('hidden');openDraftChoice();return false;
    }
    return await useBoundDraft(live,$('editor').value,'');
  }catch(e){
    if(selected===current){flagDisposition(e,current);notify(e.message)}
    return false;
  }finally{
    if(bindingDraft===binding)bindingDraft=false;
    updateSend();
  }
}
async function bindLocalReply(action){
  if(bindingDraft||editorLocked())return false;
  if(savedAlternative){openDraftChoice(action);return false}
  const current=selected,thread=current.thread_id,message=current.latest_customer_message_id||current.turns?.findLast(t=>!t.is_support&&t.role!=='support')?.id;
  if(!message){$('save-state').textContent='正在核对原邮件。可继续编辑，载入后即可保存或预览。';return false}
  const request=++opening;
  $('drafting-indicator').classList.add('hidden');
  bindingDraft=request;updateSend();
  try{
    const result=await featureRequest('/review/threads/'+encodeURIComponent(thread)+'/manual-draft','POST',{confirmed:true,message_id:message});
    if(request!==opening||selected?.thread_id!==thread)return false;
    if(result.draft?.thread_id!==thread||(latestMessageId(result.draft)&&latestMessageId(result.draft)!==message))throw Error('草稿与选中的来信不一致，请重新载入');
    if(result.existing&&hasReplyContent(draftText(result.draft))&&$('editor').value!==(draftText(result.draft))){
      savedAlternative=result.draft;$('compare-existing').classList.remove('hidden');openDraftChoice(action);return false;
    }
    return await useBoundDraft(result.draft,$('editor').value,action);
  }catch(e){
    flagDisposition(e,current);
    if(request===opening){
      $('save-state').textContent=e.message+' · 当前编辑已保留';
      if(action==='preview')throw e;
    }
    return false;
  }
  finally{if(bindingDraft===request)bindingDraft=false;updateSend()}
}
$('compare-existing').onclick=()=>openDraftChoice();
$('opening-cancel').onclick=()=>{openingCompareEditId=null;$('opening-conflict').close()};
$('opening-use-saved').onclick=()=>{
  openingCompareEditId=null;
  $('opening-conflict').close();
  if(savedAlternative?.thread_id!==selected?.thread_id)return;
  if(replyRecord){discardRecord(replyRecord.key);replyRecord=null}
  const draft=savedAlternative;savedAlternative=null;$('compare-existing').classList.add('hidden');showDraft(draft);
};
$('opening-use-edited').onclick=async()=>{
  $('opening-conflict').close();
  if(savedAlternative?.thread_id!==selected?.thread_id)return;
  if(replyRecord){
    const d=savedAlternative,r=readRecord(replyRecord.key);
    if(!r||r.terminal||d.stale)return;
    const expectedEditId = openingCompareEditId || replyRecord.editId;
    if(expectedEditId&&r.editId!==expectedEditId){
      if(!r.paused){r.paused=true;writeRecordData(r)}
      replyRecord=r;
      applyReplyRecordToEditor(selected,r);
      notify('另一标签页已有新的本机编辑，请先核对后再恢复。');
      openDraftChoice();
      return;
    }
    r.owner=journalOwner();
    const primaryKey=resourceKey(r.owner,r.resource);
    if(r.key!==primaryKey){
      const livePrimary=readRecord(primaryKey);
      if(livePrimary&&(livePrimary.pending||livePrimary.terminal)){
        r.paused=true;r.message='另一标签页已有新的本机编辑，请先处理后再恢复本页副本。';
        writeRecordData(r);noteRecord(r);notify(r.message);return;
      }
      discardRecord(r.key);r.key=primaryKey;
    }
    if(!r.draft&&r.partialFields){
      r.fields={...(r.fields||{})};
      if(!recordHasField(r,'body'))r.fields.body=draftText(d);
      for(const k of copyFields)if(!recordHasField(r,k))r.fields[k]=d[k]||'';
    }
    r.draft={id:d.id,revision:d.revision,thread_revision:d.thread_revision};r.paused=false;r.message='';r.retryAt=0;
    delete r.partialFields;
    writeRecordData(r);openingCompareEditId=null;savedAlternative=null;$('compare-existing').classList.add('hidden');showDraft(d);scheduleRecord(r.key,0);return;
  }
  openingCompareEditId=null;
  await useBoundDraft(savedAlternative,$('editor').value,conflictAction);
};
async function cancelSendPreview(){
  if($('cancel')?.disabled)return;
  const token=modalMode==='send'?approval?.token:null;
  $('confirmation').close();approval=null;
  if(token)try{await api('/review/send-previews/'+encodeURIComponent(token),'DELETE')}catch{}
}
$('cancel').onclick=cancelSendPreview;
$('confirmation').addEventListener('cancel',e=>{e.preventDefault();cancelSendPreview()});

// A correction is another message in the same thread, independent of reminders.
const originalShowReplied=showReplied;
showReplied=function(view){originalShowReplied(view);updateSend()};
$('supplement-reply').onclick=async()=>{
  if(tab!=='mail'||!selected?.thread_id||busy)return;
  if(demo)return notify('演示不创建真实补充回复');
  const tid=selected.thread_id;setBusy(true);
  try{
    await callButtonLoading('supplement-reply','准备中…',async()=>{
      const value=await featureRequest('/review/threads/'+encodeURIComponent(tid)+'/supplement','POST',{confirmed:true});
      if(tab!=='mail'||selected?.thread_id!==tid)return;
      showDraft(value.draft);$('board').classList.add('mobile-open');$('editor').focus();
      callClearFailure('supplement');
    });
  }catch(e){
    notify(e.message);callReportFailure(e,'准备补充回复失败',{actionKey:'supplement'});
  }finally{setBusy(false)}
};
function uploadOne(file,draftId,onProgress,box=inbox,owner=null,uploadKey=null){
  return new Promise((resolve,reject)=>{
    const path='/review/drafts/'+encodeURIComponent(draftId)+'/uploads';
    const xhr=new XMLHttpRequest();xhr.open('POST',path+'?filename='+encodeURIComponent(file.name));
    const header=name=>xhr.getResponseHeader?.(name)||'';
    const safeCode=value=>typeof value==='string'&&/^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$/.test(value)&&
      !(file.name&&value.toLowerCase().includes(file.name.toLowerCase()))?value:'';
    function fail(message,detail=null,clientCode=''){
      const status=xhr.status||0,requestId=header('X-Request-Id');
      const error=Object.assign(Error(message),{
        code:clientCode||safeCode(header('X-Error-Code'))||safeCode(detail?.code)||'HTTP_'+status,
        status,requestId:/^[a-zA-Z0-9_.-]{1,128}$/.test(requestId)?requestId:'',
        endpoint:'POST '+(typeof diagnosticPath==='function'?diagnosticPath(path):path),
        time:new Date().toTimeString().slice(0,8)
      });
      const retry=header('Retry-After');
      if(retry)error.retryAt=/^\d+$/.test(retry)?Date.now()+Number(retry)*1000:Date.parse(retry);
      reject(error);
    }
    for(const [k,v] of Object.entries(mailboxHeaders(box)))xhr.setRequestHeader(k,v);
    if(owner)xhr.setRequestHeader('X-Workbench-Actor',owner);
    if(uploadKey)xhr.setRequestHeader('X-Upload-Request',uploadKey);
    xhr.withCredentials=true;xhr.timeout=180000;xhr.setRequestHeader('Content-Type','application/octet-stream');
    xhr.upload.onprogress=e=>onProgress(e.lengthComputable?Math.round(e.loaded/e.total*100):null);
    xhr.onerror=()=>fail('上传连接失败，请检查网络。',null,'CLIENT_NETWORK_ERROR');
    xhr.ontimeout=()=>fail('附件上传超时，请重试。',null,'CLIENT_TIMEOUT');
    xhr.onload=()=>{
      if(mailboxDirectory&&!liveBox(box))return fail('附件所属邮箱已变更，请核对原邮箱。',null,'MAILBOX_CHANGED');
      if(header('X-Mailbox-State'))mailboxFailure?.(box,{status:403});
      let value;
      try{value=JSON.parse(xhr.responseText)}catch{return fail('服务器未能接收附件。')}
      if(xhr.status>=200&&xhr.status<300)return resolve(value);
      const detail=value?.detail;
      fail(typeof detail==='string'?detail:detail?.message||'附件上传失败',detail);
    };
    xhr.send(file);
  });
}
async function uploadFiles(files){
  const list=[...files];if(!list.length)return;
  try{
    if(selected?.storedReview&&!(await bindStoredTools()))return;
    if(!composerState||editorLocked())return;
    if(list.length+composerState.uploads.length>20)return uploadFailure('每封最多 20 个附件');
    if(list.reduce((n,f)=>n+f.size,0)+composerState.uploads.reduce((n,f)=>n+f.size,0)>50*1048576)return uploadFailure('附件合计不能超过 50 MB');
    await queueFiles('reply',list);
  }finally{$('upload-input').value=''}
}
$('add-upload').onclick=()=>$('upload-input').click();
$('upload-input').onchange=()=>uploadFiles($('upload-input').files);
const composePanel=document.querySelector('.compose');
composePanel.addEventListener('dragover',e=>{if((composerState||selected?.storedReview)&&!busy){e.preventDefault();composePanel.classList.add('drop-active')}});
composePanel.addEventListener('dragleave',()=>composePanel.classList.remove('drop-active'));
composePanel.addEventListener('drop',e=>{e.preventDefault();composePanel.classList.remove('drop-active');uploadFiles(e.dataTransfer.files)});

// Only a mailbox authorized for this session can be used to send.
let channels=null,mailSession=0,mailOwner='',write=null;
function requestUUID(){
  if(crypto.randomUUID)return crypto.randomUUID();
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
  return [...bytes].map((b,i)=>([4,6,8,10].includes(i)?'-':'')+b.toString(16).padStart(2,'0')).join('');
}
const signatureReady=(prefs=settingsData)=>Number.isInteger(prefs?.personal?.revision)&&typeof prefs.personal.signature==='string';
const signatureRevision=(prefs=settingsData)=>personalMode&&signatureReady(prefs)?{signature_revision:prefs.personal.revision}:{};
function showSignature(node,body){
  const prefs=node===$('write-signature')?writeSettings():settingsData;
  const sig=personalMode&&signatureReady(prefs)?prefs.personal.signature:'';
  // Match reply_format.signed_reply. Keep the original Gmail text editable.
  const signed=node===$('reply-signature')&&!selected?.new_mail&&/(?:^|\n)[ \t]*(?:此致(?:[，,]?[ \t]*敬礼)?|祝好|顺祝商祺|(?:best|kind|warm) regards|regards|sincerely)[ \t]*(?:[,，][ \t]*(?:\r?\n[ \t]*)?|\r?\n[ \t]*)ikarao[ \t]*(?:团队|團隊|客户支持团队|客服团队|客户服务团队|(?:support )?team)[ \t.。!！]*\s*$/i.test(body);
  node.textContent=signed?'':sig;
  node.classList.toggle('hidden',signed||!sig||!body.trim()||body===sig||body.endsWith('\n\n'+sig));
}
function renderPersonalTail(){
  const editor=$('editor');
  showSignature($('reply-signature'),selected?.verifying?'':editor.value);
  const bound=selected&&currentBox()&&!!status.mailbox&&(!isUnified()||boxEqual(replyBinding,inbox));
  $('reply-from-row').classList.toggle('hidden',!bound);
  $('reply-from').textContent=bound?inbox?.email||status.mailbox:'';
  const reason=routeBlock(selected)||(personalMode&&!signatureReady()?'签名设置尚未载入，请打开设置核对。':'');
  $('reply-route').textContent=reason;$('reply-route').classList.toggle('hidden',!reason);
}
function currentRow(view){
  return view&&rows.find(r=>sameInboxRow(r)&&r.thread_id===view.thread_id&&(!r.latest_customer_message_id||!latestMessageId(view)||r.latest_customer_message_id===latestMessageId(view)));
}
function routeBlock(view){
  if(!view||demo)return '';
  if(isUnified()&&(!replyBinding||!boxEqual(replyBinding,inbox)))return '请重新核对原收件邮箱。';
  if(!currentBox())return '当前邮箱不可用，请重新核对授权。';
  const row=currentRow(view),source=view.channel||row?.channel;
  if(view.can_send===false||row?.can_send===false||source&&source!=='official')
    return view.channel_reason||row?.channel_reason||'此渠道暂不支持发信，请在来源平台处理。';
  if(!personalMode)return '';
  const route=verifiedMailbox();
  if(!route?.available||!route.can_send)return route?.reason||'当前邮箱暂不可发送，请核对账号配置。';
  return '';
}
function renderContact(){
  const row=currentRow(selected),source=row?.mailbox_channel||selected?.channel_label||row?.channel_label;
  const due=customerTime(selected?.deadline_ms||row?.deadline_ms);
  const data=customerThread===selected?.thread_id?customerData:null;
  const hit=selected?.phone_hit===true||row?.phone_hit===true||data?.phone_hit===true;
  $('thread-priority').classList.toggle('hidden',!hit);
  $('thread-priority').textContent=hit?'此来信匹配到电话联系记录':'';
  $('contact-evidence').textContent=[source?'来信渠道 · '+source:'',due?'截止 '+due:'',hit?'电话联系记录命中':''].filter(Boolean).join('　');

}
// The address displayed here is never used to infer a fallback account.
let mbFetch=0,mbEdit=null,mbBusy=false,mbUsers=[],oauth=null,mbAction=0;
const mbAdmin=()=>status.user?.role==='admin'&&mailboxDirectory?.admin===true;
const mbStatus=m=>m.status==='reauth_required'&&['unverified','temporary'].includes(m.auth_state)?'待检测':({connected:'已授权',disabled:'已停用',reauth_required:'需重新授权',unconfigured:'未配置'})[m.status]||'暂不可用';
const boxName=m=>m.sender_name?m.sender_name+' <'+m.email+'>':m.email;
function mbMessage(text='',error=false){
  $('mb-message').textContent=text;$('mb-message').classList.toggle('error',error);
}
// One mailbox per page. Never substitute another available account for a failed one.
let healthBusy=false,healthMessage='',checkedTime=null;
function statusBox(){
  const id=inbox?.id??new URLSearchParams(location.search).get('inbox')??mailboxDirectory?.selected_id;
  return id?boxList().find(b=>b.id===id&&(!inbox||b.email===inbox.email)):boxList().length===1?boxList()[0]:null;
}
const canCheck=m=>mbAdmin()&&m?.enabled&&m.status==='reauth_required';
function syncTime(epoch){
  if(!Number.isFinite(epoch)||epoch<=0)return '';
  const d=new Date(epoch*1000),today=d.toDateString()===new Date().toDateString();
  return (today?'':d.toLocaleDateString('zh-CN')+' ')+d.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
}
function unifiedAbnormalSources(){
  if(!isUnified())return [];
  if(!mailSync?.sources?.length){
    return (mailSync?.paused||[]).map(note=>({email:note.split(' ')[0],sync:{sync_paused:true}}));
  }
  return mailSync.sources.filter(({sync})=>sync&&(sync.sync_paused||sync.older_paused||sync.older_error||
    sync.auto_recovering||sync.error||sync.sync_error||sync.can_retry===true));
}
function unifiedRetryTargets(sources=unifiedAbnormalSources()){
  return sources.filter(({sync})=>sync.can_retry===true||(sync.can_retry===undefined&&
    sync.error!=='gmail_rate_limited'&&sync.sync_error!=='gmail_rate_limited'&&
    (sync.sync_paused||sync.older_paused||sync.auto_recovering)));
}
function applySyncResults(results){
  if(!Array.isArray(results)||!mailSync.sources)return;
  const byId=new Map(results.map(row=>[row.id,row]));
  for(const {id,sync} of mailSync.sources){
    const row=byId.get(id);
    if(!row||row.status==='failed'||!sync)continue;
    for(const key of ['sync_error','can_retry','sync_paused','auto_recovering','older_paused','older_error','next_sync']){
      if(Object.hasOwn(row,key))sync[key]=row[key];
    }
    sync.error=sync.sync_error;
  }
  mailSync.paused=pausedMailboxNotes(mailSync.sources);
  if(!paging&&!pageFailed)showListProgress(mailboxTotal);
  renderOperational();
}
function operationStatus(){
  const m=statusBox(),active=currentBox(),h=active?automation.health:null;
  const notes=[],warn=(title,impact,action='',label='')=>notes.push({title,impact,action,label});
  const needsAuth=['revoked','mismatch'].includes(m?.auth_state);
  const aiFailed=automation.last_status==='failed'||automation.last_failed>0;
  const probeCopy='网络瞬断，系统将自动低频探测恢复，也可手动立即重试。';
  const retryAction=h?.can_retry?(isUnified()?'sync_all':'sync'):'';
  const cooling=h?.sync_phase_status==='rate_limited_cooling';
  const abnormal=unifiedAbnormalSources();
  if(retryAction==='sync_all'&&m&&!healthReadFailed&&!abnormal.some(box=>box.email===m.email)){
    abnormal.push({email:m.email,sync:{can_retry:true,auto_recovering:h.auto_recovering,
      sync_paused:h.sync_error==='retries_exhausted',older_paused:h.older_paused}});
  }
  const retryTargets=unifiedRetryTargets(abnormal).filter(box=>!(cooling&&box.email===m?.email));
  if(abnormal.length){
    const impact=abnormal.map(box=>{
      const {email,sync}=box;
      const retry=retryTargets.includes(box);
      const next=!retry&&sync.next_sync?' 下次检查 '+syncTime(sync.next_sync)+'。':'';
      if(sync.sync_paused)return email+' 自动同步已暂停。'+next;
      if(sync.error==='gmail_rate_limited'||sync.sync_error==='gmail_rate_limited')return email+' 邮件同步限流冷却中。'+next;
      if(sync.older_paused||sync.older_error)return email+' 历史邮件补同步异常。'+next;
      if(sync.auto_recovering&&retry)return email+' '+probeCopy;
      return email+' 同步异常。'+next;
    }).join(' ');
    warn('邮件同步异常',impact,retryTargets.length?'sync_all':'',retryTargets.length>1?'全部立即重试':'立即重试');
  }
  if(!active){
    if(canCheck(m)){
      const auth=needsAuth&&mailboxDirectory.oauth_configured;
      warn(needsAuth?'邮箱需重连':'邮箱连接待核实',needsAuth?'此邮箱已停止收发。'+(auth?'请重新授权原邮箱。':'请管理员修复原邮箱授权后重新检测。'):'此邮箱暂时无法收发，请先核对原邮箱连接。',
        auth?'authorize':'check',auth?'重新授权':'重新检测连接');
    }else warn('邮箱不可用',mbAdmin()?'请检查邮箱配置或选择可用的收件箱。':'请选择可用收件箱或联系管理员核对权限。',mbAdmin()?'manage':'', '邮箱管理');
  }else if(healthReadFailed)warn('状态更新失败','暂时无法核实同步和起草状态。','refresh','重新检查');
  else{
    if(h?.sync_error!=='retries_exhausted'&&cooling&&h.retry_at){
      const left=Math.max(0,Math.ceil(h.retry_at-Date.now()/1000));
      warn('邮件同步冷却中',left?'预计 '+syncTime(h.retry_at)+' 后自动探测（约 '+left+' 秒）。':'等待后台探测，仍可查看已有邮件。');
    }else if(h?.auto_recovering&&!cooling&&(!h.sync_error||h.sync_error==='sync_failed')){
      if(!retryTargets.some(box=>box.email===m?.email&&box.sync.auto_recovering))
        warn('邮件同步异常',probeCopy,retryAction,'立即重试');
    }else if(h?.sync_error){
      const impact=({retries_exhausted:'已连续重试 3 次仍失败，自动同步已暂停。请检查邮箱连接后手动重试。',gmail_rate_limited:'邮箱服务限流，新邮件可能延迟。请等待自动重试。',storage_low:'存储空间不足，邮件同步已暂停。请联系管理员。',unavailable:'无法读取同步记录，请联系管理员检查服务。',history_expired:'同步记录已过期，部分邮件可能延迟。'})[h.sync_error]||'新邮件可能延迟，仍可查看已载入的邮件。';
      warn('邮件同步异常',impact,retryAction,'立即重试');
    }
    if(h?.older_paused)warn('历史邮件补同步已暂停','已连续重试 3 次仍失败，请检查邮箱连接后手动重试。',retryAction,'立即重试');
    else if(h?.recovery_required||h?.repair_pending||h?.older_error)warn('部分邮件待同步',h.recovery_required?'部分邮件可能缺失，请管理员核对同步记录。':'部分历史邮件或附件尚未同步完整。');
    if(h?.ai_paused||automation.enabled&&automation.ready===false||aiFailed){
      const paused=h?.ai_paused||automation.enabled&&!automation.ready;
      warn(paused?'AI 起草已暂停':'部分草稿生成失败',paused?'暂时无法自动起草，仍可手动回复。':'最近的起草任务有失败，仍可手动回复。','manual','手写回复');
    }
  }
  if(!selected||selected.reply_state==='notice'||(!selected.localReply&&!selected.revision)||$('editor').disabled||$('editor').readOnly||!editable())for(const n of notes)if(n.action==='manual')n.action='';
  return {m,h,active,notes,needsAuth,aiFailed};
}
renderOperational=()=>{
  if(demo||!mailboxDirectory)return;
  const {m,h,active,notes,needsAuth,aiFailed}=operationStatus(),first=notes[0];
  if(active&&m&&h?.last_success)checkedTime={id:m.id,time:h.last_success};
  const time=syncTime(h?.last_success??(m&&checkedTime?.id===m.id?checkedTime.time:null));
  const good=!first&&h?.sync_enabled&&!!h.last_success;
  const badge=$('auto-status');
  badge.disabled=false;badge.textContent=first?'运行异常':good?'运行正常':'运行状态';
  badge.title=first?.title||'运行状态与自动起草设置';
  badge.classList.toggle('problem',!!first);badge.classList.toggle('working',!!good);
  $('health-strip').classList.toggle('hidden',!first);
  $('health-title').textContent=first?.title||'';
  $('health-last').textContent=time?'上次同步成功 '+time:'';
  // The timestamp belongs to the selected account only.
  $('health-last').classList.toggle('hidden',!time||isUnified());
  $('health-impact').textContent=first?.impact||'';
  $('health-account').textContent=m?.email||'未选择可用邮箱';
  $('health-auth').textContent=active?'已连接':needsAuth?'需要重新授权':canCheck(m)?'待核实':m?mbStatus(m):'不可用';
  $('health-sync').textContent=!active?'连接不可用':healthReadFailed||!h?'暂时无法核实':h.sync_error?'同步异常':!h.sync_enabled?'未启用':h.recovery_required||h.repair_pending||h.older_error?'部分待同步':time?'正常':'等待首次同步';
  $('health-time').textContent=time||(!active||healthReadFailed||!h||h.sync_error==='unavailable'?'暂时无法读取':'暂无成功记录');
  $('health-ai').textContent=!active||healthReadFailed?'暂时无法核实':h?.ai_paused?'服务暂时暂停':aiFailed?'最近有失败':!automation.enabled?'自动起草已关闭':!automation.ready?'未就绪':['running','queued'].includes(automation.last_status)?'正在生成':'自动起草已开启';
  const lines=notes.map(n=>n.title+' · '+n.impact);
  if(h?.sync_error&&h.next_sync>Date.now()/1000&&h.sync_enabled&&!healthReadFailed)lines.push('下次计划同步 '+syncTime(h.next_sync));
  $('health-explain').textContent=lines.join('\n');$('health-explain').classList.toggle('hidden',!lines.length);
  $('health-manage').classList.toggle('hidden',!mbAdmin());
  $('health-automation').classList.toggle('hidden',!active);
  $('health-feedback').textContent=healthMessage;
  for(const id of ['health-action','health-panel-action']){
    const b=$(id);
    b.classList.toggle('hidden',!first?.action||id==='health-panel-action'&&first.action==='manage');
    b.textContent=healthBusy?'正在检查…':first?.label||'';b.disabled=healthBusy;
    b.onclick=()=>runHealth(first?.action,m);
  }
};
// Update text only; the countdown never issues a request.
setInterval(()=>{
  if(!document.hidden&&automation?.health?.sync_phase_status==='rate_limited_cooling')renderOperational();
},1000);
async function manageStatus(m){
  if(!mbAdmin())return;
  $('health-panel').close();await openSettings();
  if(!$('settings-dialog').open)return;
  await $('to-mailboxes').onclick();
  const current=boxList().find(b=>boxEqual(m,b));
  if(m&&current&&$('mailboxes-dialog').open){editBox(current);$('mb-authorize').focus()}
}
async function runHealth(action,m,fromEditor=false){
  if(!action||healthBusy||mbBusy||oauth)return;
  if(action==='manage'||action==='authorize')return manageStatus(action==='authorize'?m:null);
  if(action==='manual'){
    $('health-panel').close();
    if(selected&&editable()&&!$('editor').readOnly&&!$('editor').disabled){$('board').classList.add('mobile-open');$('editor').focus()}
    else notify('请选择可编辑的来信。');
    return;
  }
  if(fromEditor&&boxChanged())return mbMessage('请先保存邮箱设置，再检测连接。',true);
  const actorId=status?.user?.id||null;
  const staleRetry=()=>action==='sync_all'&&(!isUnified()||(actorId&&status?.user?.id!==actorId));
  healthBusy=true;healthMessage='';renderOperational();$('mb-recheck').disabled=true;
  try{
    if(action==='check'&&canCheck(m)){
      if(fromEditor){mbBusy=true;$('mb-editor').inert=true;$('mb-authorize').disabled=true}
      const result=await api('/review/mailboxes/'+encodeURIComponent(m.id)+'/recheck','POST',{revision:m.revision});
      if(!result.ok)throw Error('未能核实原邮箱，连接状态未变。');
      if(!await refreshBoxes())return;
      const fresh=boxList().find(b=>b.id===m.id&&b.email===m.email&&boxValid(b));
      if(!fresh)throw Error('邮箱状态已变化，请重新检查。');
      healthMessage='已核实原邮箱，连接已恢复。';
      if(fromEditor){mbBusy=false;editBox(fresh);mbMessage(healthMessage)}
      else if(!inbox&&!protectEditor()&&!hasNewChanges()&&!busy&&!navigating){
        const url=new URL(location.href);url.searchParams.set('inbox',m.id);location.replace(url.href);return;
      }
    }else if(action==='sync_all'&&isUnified()){
      ++healthVersion;
      let result;
      try{
        result=await api('/review/sync-retry-all','POST',{},null,actorId);
      }finally{
        ++healthVersion;
      }
      if(staleRetry())return;
      ++mailSyncVersion;
      applySyncResults(result.results);
      await refreshAutomation();
      if(staleRetry())return;
      if(!protectEditor()&&!busy&&!navigating&&!$('draft-list').scrollTop)await load(false,false,true);
      if(staleRetry())return;
      const unresolved=healthReadFailed||result.failed_count||unifiedAbnormalSources().length||
        (currentBox()&&(automation.health?.sync_error||automation.health?.older_paused||automation.health?.older_error))||
        result.results?.some(row=>row.status==='skipped'&&(row.sync_error||row.older_error||row.older_paused));
      healthMessage=result.updated_count>0&&result.updated_count===result.retryable&&!unresolved?'全部异常邮箱同步已恢复。':
        result.updated_count>0?`已恢复 ${result.updated_count}/${result.retryable} 个可重试邮箱的同步，请查看其余邮箱状态。`:
        '已请求重试，尚未确认同步成功，请稍后查看状态。';
    }else if(action==='sync'&&boxEqual(m,inbox)&&currentBox()){
      ++healthVersion;
      const result=await api('/review/sync-retry','POST',{},m);
      if(!boxEqual(m,inbox)||!currentBox())return;
      await refreshAutomation();
      healthMessage=result.updated?'邮件同步已更新。':'尚未确认同步成功，请稍后查看状态。';
      if(result.updated&&!protectEditor()&&!busy&&!navigating&&!$('draft-list').scrollTop)await load(false,false,true);
    }else if(action==='refresh')await refreshAutomation();
    if(healthMessage&&!$('health-panel').open&&!fromEditor)notify(healthMessage);
  }catch(e){
    if(staleRetry())return;
    healthMessage=e.message;
    if(fromEditor)mbMessage(healthMessage,true);
    else if(!$('health-panel').open)notify(healthMessage);
    if((action==='sync'||action==='sync_all'&&e.status!==403)&&currentBox())await refreshAutomation();
  }finally{
    if(fromEditor){mbBusy=false;$('mb-editor').inert=false;$('mb-authorize').disabled=!mailboxDirectory.oauth_configured||!!oauth}
    healthBusy=false;$('mb-recheck').disabled=false;renderOperational();
  }
}
$('mb-recheck').onclick=()=>runHealth('check',mbEdit,true);
$('auto-status').onclick=$('health-details').onclick=async()=>{
  if(demo)return notify('演示未连接邮箱');
  healthMessage='';renderOperational();$('health-panel').showModal();
  if(currentBox())await refreshAutomation();
  else if(mbAdmin()){
    const original=statusBox();
    try{
      await refreshBoxes();
      if(original&&boxEqual(original,statusBox())&&!currentBox()){
        const data=await api('/review/mailboxes/stability/status');
        checkedTime={id:original.id,time:data.mailboxes.find(b=>b.id===original.id)?.sync?.last_success};
      }
    }catch{healthMessage='暂时无法读取最新连接记录。'}
    renderOperational();
  }
};
$('health-close').onclick=()=>$('health-panel').close();
$('health-manage').onclick=()=>manageStatus(null);
$('health-automation').onclick=()=>{$('health-panel').close();return openAutomationPanel()};

function checkDirectory(data){
  if(!Array.isArray(data?.mailboxes)||data.mailboxes.some(b=>!b?.id||!b.email||!Number.isInteger(b.revision))||
     new Set(data.mailboxes.map(b=>b.id)).size!==data.mailboxes.length)throw Error('未能核实邮箱列表，请刷新。');
  return data;
}
mailboxStart=async()=>{
  ++mbFetch;
  // Refuse unscoped mail operations while authentication is pending.
  mailboxDirectory??={mailboxes:[]};
  $('new-mail').disabled=true;
  mailboxDirectory=checkDirectory(await api('/review/mailboxes'));
  const id=new URLSearchParams(location.search).get('inbox')??mailboxDirectory.selected_id;
  inbox=boxList().find(m=>m.id===id&&boxValid(m))||null;
  if(inbox){
    const state=await api('/review/status').catch(e=>{
      if(!e.mailboxState)throw e;
      return {};
    });
    if(state.mailbox?.toLowerCase()===inbox.email.toLowerCase()){
      // Pin even the initial server selection. A reload after revocation must
      // not silently open the next account in the directory.
      const url=new URL(location.href);
      if(!isUnified()&&!url.searchParams.has('inbox')){url.searchParams.set('inbox',id);history.replaceState(null,'',url.href)}
      syncOnlineChat(state.online_chat,state.user);
      return state;
    }
    inbox=null;
  }
  if(isUnified()&&id)explicitMailboxPick=true;
  const profile=await api('/review/profile','GET',undefined,null);
  syncOnlineChat(profile.online_chat,profile.user);
  return {user:profile.user,mailbox:'',send_enabled:false,mailbox_connected:false,online_chat:profile.online_chat};
};
mailboxChooser=()=>{
  const available=boxList().filter(boxValid),select=$('inbox-selector'),ready=currentBox();
  select.replaceChildren();
  if(!ready)select.add(new Option('请选择收件箱',''));
  for(const m of available)select.add(new Option(m.email,m.id));
  select.value=ready?inbox.id:'';
  select.title=ready?'切换收件箱 · '+inbox.email:'请选择可用邮箱';
  select.classList.toggle('hidden',!available.length);
  $('mailbox').classList.toggle('hidden',!!available.length);
  $('mailbox').textContent=ready?inbox.email:'暂无可用邮箱';
  $('to-mailboxes').classList.toggle('hidden',!mbAdmin());
  $('mailbox-count').textContent=available.length+' 个可用';
  $('priority-sort').classList.toggle('hidden',!isUnified());
  if(isUnified()){
    const source=$('mail-source-filter'),previous=source.dataset.initialized?source.value:new URLSearchParams(location.search).get('source')||'all';
    source.replaceChildren(new Option('全部邮箱','all'));
    for(const box of available)source.add(new Option(sourceTitle(box),box.id));
    // A revoked filtered mailbox must not silently expand the list to all mailboxes.
    if(previous!=='all'&&!available.some(b=>b.id===previous))source.add(new Option('原邮箱不可用',previous));
    source.value=previous;source.dataset.initialized='1';
    source.classList.remove('hidden');select.classList.add('hidden');
    $('mailbox').classList.remove('hidden');$('mailbox').textContent='统一收件箱';
  }
  $('new-mail').disabled=isUnified()?!available.length:!ready;
  if(!ready){
    if(!isUnified())clearInterval(pollTimer);
    $('list-state').textContent=available.length?'请在顶部选择收件箱。':mbAdmin()?'请在设置的邮箱管理中添加或重新授权邮箱。':'暂无可用邮箱，请联系管理员分配。';
  }
  renderOperational();
};
$('inbox-selector').onchange=()=>{
  const select=$('inbox-selector'),id=select.value;
  select.value=currentBox()?inbox.id:'';
  if(!boxList().some(m=>boxValid(m)&&m.id===id))return;
  if(oauth)return notify('请先完成邮箱授权。');
  if(storageFailures.size||fileTransactions||write?.busy||uploading||removing||customerSaving||editingProfile()||busy||navigating||dispositionBusy||rewritePending||archiveRange?.downloading)
    return notify('当前有尚未落盘的修改或操作正在进行，请核对后再切换邮箱。');
  const target=new URL(location.href);target.searchParams.set('inbox',id);target.hash='';
  // A fresh document isolates old timers, blobs, draft IDs and preview tokens.
  stopThreadSummary();
  location.replace(target.href);
};
async function refreshBoxes(){
  const ticket=++mbFetch,data=checkDirectory(await api('/review/mailboxes'));
  if(ticket!==mbFetch)return false;
  mailboxDirectory=data;
  const fresh=boxList().find(b=>b.id===inbox?.id&&b.email===inbox.email&&boxValid(b));
  if(inbox&&!boxEqual(inbox,fresh))stopThreadSummary();
  if(isUnified()&&inbox&&!boxEqual(inbox,fresh)){
    // Never retain a writable draft after a mailbox grant or revision changes.
    ++selectionVersion;++inboxEpoch;stopPresence();emptyQueueSelection();customerCache.clear();detailCache.clear();
    if(archiveRange?.box&&!liveBox(archiveRange.box))resetArchiveExport();
    explicitMailboxPick=true;replyBinding=null;approval=null;
    if($('confirmation').open)$('confirmation').close();
    rows=rows.filter(row=>rowMailbox(row));renderList();
    ++listVersion;paging=false;next='';
  }
  if(fresh&&(!boxEqual(fresh,inbox)||!settingsData&&!channels&&$('new-mail').disabled)){
    inbox=fresh;settingsData=null;channels=null;detailCache.clear();customerCache.clear();
    if(selected)selectDraftLanguage(selected);
    void mailToolsStart();void refreshAutomation().catch(()=>{});startPolling();
  }
  if(!fresh&&inbox&&(isUnified()||!$('new-mail').disabled)){
    ++mailSession;++listVersion;++opening;channels=null;settingsData=null;
    clearTimeout(customerPollTimer);stopPresence();detailCache.clear();customerCache.clear();
    if(isUnified()){inbox=null;status={...status,mailbox:'',send_enabled:false}}
    $('list-state').textContent='邮箱不可用，请重新核对授权。';
  }
  mailboxChooser();updateSend();
  if(write){
    const renewed=boxList().find(m=>m.id===write.box?.id&&m.email===write.box.email&&boxValid(m));
    if(renewed&&!boxEqual(renewed,write.box)&&!write.busy&&!write.preview)void setWriter(renewed,false);
    renderWrite();
  }
  return true;
}
refreshDirectory=refreshBoxes;
const failureRefreshes=new Map();
mailboxFailure=(box,response)=>{
  if(!box||!liveBox(box))return;
  const code=response.headers?.get?.('X-Mailbox-State');
  if(!code&&response.status!==403)return;
  const key=JSON.stringify([status.user?.id,inboxEpoch,box.id,box.revision]);
  if(failureRefreshes.has(key))return;
  failureRefreshes.set(key,refreshBoxes().catch(()=>{}).finally(()=>failureRefreshes.delete(key)));
};
function listBoxes(){
  mbEdit=null;mbMessage();
  $('mb-title').textContent='邮箱管理';
  $('mb-back').title='返回工作台设置';$('mb-back').setAttribute('aria-label',$('mb-back').title);
  $('mb-overview').classList.remove('hidden');
  for(const id of ['mb-footer','mb-editor'])$(id).classList.add('hidden');
  $('mb-add').disabled=!mailboxDirectory.oauth_configured||!!oauth||mbBusy;
  $('mb-help').textContent=mailboxDirectory.oauth_configured?'授权后可分配客服。新邮箱默认关闭自动起草。':'Google 授权尚未配置，暂不能添加或重新授权。';
  $('mb-list').replaceChildren();
  for(const m of boxList()){
    const b=document.createElement('button');b.type='button';b.className='mb-entry';
    const members=m.member_ids==null?'全体客服':m.member_ids.length?m.member_ids.length+' 位客服':'仅管理员';
    b.innerHTML='<span>'+esc(m.email)+'<small>'+esc([m.channel,members,m.auto_draft?'自动起草已开启':'自动起草已关闭'].join(' · '))+'</small></span><span class="mb-tag'+(boxValid(m)?' ok':'')+'">'+esc(mbStatus(m))+' ›</span>';
    b.onclick=()=>editBox(m);$('mb-list').append(b);
  }
  if(!boxList().length)$('mb-list').textContent='尚未添加邮箱。';
  $('mb-scroll').scrollTop=0;
}
function editBox(m){
  if(!mbAdmin()||mbBusy)return;
  mbEdit=m;mbMessage();
  $('mb-title').textContent='邮箱设置';
  $('mb-back').title='返回邮箱管理';$('mb-back').setAttribute('aria-label',$('mb-back').title);
  $('mb-overview').classList.add('hidden');
  for(const id of ['mb-editor','mb-footer'])$(id).classList.remove('hidden');
  $('mb-email').textContent=m.email;
  $('mb-state').textContent=mbStatus(m);$('mb-state').classList.toggle('ok',boxValid(m));
  $('mb-channel').value=m.channel;$('mb-name').value=m.sender_name||'';
  $('mb-signature').value=m.default_signature??'';$('mb-auto').checked=!!m.auto_draft;
  $('mb-auto').disabled=!boxValid(m)&&!m.auto_draft;
  $('mb-language').replaceChildren(...Array.from($('reply-language').options,o=>new Option(o.value==='auto'?'跟随客户语言':o.textContent,o.value)));
  $('mb-language').value=m.auto_reply_language??m.reply_language??'auto';
  $('mb-members').replaceChildren();
  for(const u of mbUsers){
    const label=document.createElement('label'),check=document.createElement('input');
    label.className='mb-check';check.type='checkbox';check.value=u.id;check.checked=m.member_ids==null||m.member_ids.includes(u.id);
    label.append(check,u.name);$('mb-members').append(label);
  }
  if(!mbUsers.length)$('mb-members').textContent='暂无启用的客服账号。';
  $('mb-recheck').classList.toggle('hidden',!canCheck(m));
  $('mb-toggle').textContent=m.enabled?'停用':'启用';
  $('mb-authorize').disabled=!mailboxDirectory.oauth_configured||!!oauth;
  $('mb-authorize').title=mailboxDirectory.oauth_configured?'重新授权此邮箱':'Google 授权尚未配置';
  $('mb-scroll').scrollTop=0;
}
function boxChanges(){
  const values={channel:$('mb-channel').value.trim(),sender_name:$('mb-name').value.trim(),default_signature:$('mb-signature').value,auto_draft:$('mb-auto').checked,reply_language:$('mb-language').value};
  const defaults={...mbEdit,reply_language:mbEdit.auto_reply_language??mbEdit.reply_language??'auto'};
  const result=Object.fromEntries(Object.entries(values).filter(([k,v])=>v!==defaults[k]));
  const ids=[...$('mb-members').querySelectorAll('input:checked')].map(c=>c.value);
  if(mbEdit.member_ids==null?ids.length!==mbUsers.length:JSON.stringify(ids.slice().sort())!==JSON.stringify(mbEdit.member_ids.filter(id=>mbUsers.some(u=>u.id===id)).sort()))result.member_ids=ids;
  return result;
}
function boxChanged(){return !!mbEdit&&Object.keys(boxChanges()).length>0}
function manageBack(close=false){
  if(mbBusy)return;
  if(boxChanged()&&!confirm('放弃尚未保存的邮箱设置？'))return;
  if(mbEdit&&!close)return listBoxes();
  mbEdit=null;++mbAction;$('mailboxes-dialog').close();
  if(close)$('settings-dialog').close();
  else if($('settings-dialog').open){
    settingsBox=inbox;signaturePrefs=settingsData;
    showSettingsPage();
    $('to-mailboxes').focus();
  }
}
$('mb-back').onclick=()=>manageBack();
$('mb-close').onclick=()=>manageBack(true);
$('mailboxes-dialog').addEventListener('cancel',event=>{event.preventDefault();manageBack()});
$('to-mailboxes').onclick=async()=>{
  if(!mbAdmin())return;
  const ticket=++mbAction;
  $('mailboxes-dialog').showModal();listBoxes();$('mb-list').textContent='正在读取邮箱…';$('mb-add').disabled=true;
  try{
    const [ready,members]=await Promise.all([refreshBoxes(),api('/review/users')]);
    if(ticket!==mbAction||!ready||!mbAdmin())return;
    mbUsers=members.users.filter(u=>u.role==='staff'&&u.active);
    listBoxes();
  }catch(e){if(ticket===mbAction){$('mb-list').textContent='';mbMessage(e.message,true)}}
};
async function changeBox(changes){
  if(!mbAdmin()||!mbEdit||mbBusy)return;
  const target=mbEdit;
  if(!Object.keys(changes).length)return listBoxes();
  mbBusy=true;mbMessage('正在保存…');$('mb-editor').inert=true;
  for(const id of ['mb-save','mb-toggle','mb-authorize','mb-close','mb-back'])$(id).disabled=true;
  try{
    await api('/review/mailboxes/'+encodeURIComponent(target.id),'PUT',{revision:target.revision,...changes});
    await refreshBoxes();listBoxes();mbMessage('邮箱设置已保存。');
  }catch(e){
    if(e.status===409)await refreshBoxes().catch(()=>{});
    mbMessage(e.status===409?'邮箱配置已变化，输入已保留。请返回列表重新核对。':e.message,true);
  }finally{
    mbBusy=false;$('mb-editor').inert=false;
    for(const id of ['mb-save','mb-toggle','mb-close','mb-back'])$(id).disabled=false;
    $('mb-authorize').disabled=$('mb-add').disabled=!mailboxDirectory.oauth_configured||!!oauth;
  }
}
$('mb-save').onclick=()=>{
  if(!$('mb-channel').value.trim())return mbMessage('请填写渠道名称。',true);
  void changeBox(boxChanges());
};
$('mb-toggle').onclick=()=>{
  if(!mbEdit||mbBusy)return;
  if(boxChanged())return mbMessage('请先保存本页修改。',true);
  if(mbEdit.enabled&&(!confirm('停用 '+mbEdit.email+' 后，该邮箱将暂停收发处理。确认停用？')))return;
  void changeBox({enabled:!mbEdit.enabled});
};
// Authorization happens in another window. A success message only asks the
// server to refresh grants; it does not supply an address or credentials.
function oauthNote(text,error=false){
  if(oauth?.source==='write')writeNote(text,error);
  else mbMessage(text,error);
}
function stopOAuth(){
  if(!oauth)return;
  clearInterval(oauth.timer);oauth=null;
  $('mb-auth').classList.add('hidden');
  $('mb-add').disabled=$('mb-authorize').disabled=!mailboxDirectory.oauth_configured;
  if(write)renderWrite();
}
async function checkOAuth(ok){
  const op=oauth;
  if(!op)return;
  if(op.checking){if(typeof ok==='boolean')op.pending=ok;return}
  op.checking=true;
  try{
    if(!await refreshBoxes()||oauth!==op)return;
    const added=boxList().filter(m=>boxValid(m)&&!op.previous.has(m.id));
    const updated=op.target&&boxList().find(m=>m.id===op.target.id&&m.email===op.target.email&&m.revision!==op.target.revision);
    if(ok==null&&!op.popup.closed&&Date.now()<op.expires)return;
    if(op.source==='manage'&&$('mailboxes-dialog').open&&!boxChanged()){
      listBoxes();if(updated)editBox(updated);
    }
    if(ok===false)oauthNote('授权未完成，原有内容已保留。',true);
    else if(ok===true&&op.source==='write'&&added.length===1&&write===op.writer&&!write.draft&&!write.busy&&write.manualSender===op.manualSender&&write.box?.id===op.original?.id&&!write.preview){
      stopOAuth();await setWriter(added[0]);return;
    }else oauthNote(updated||added.length||ok?'授权已返回，邮箱列表已更新。':'未发现新授权，请核对 Google 授权结果。',!ok&&!updated&&!added.length);
    stopOAuth();
  }catch(e){if(op===oauth){oauthNote(e.message,true);stopOAuth()}}
  finally{
    op.checking=false;
    if(oauth===op&&typeof op.pending==='boolean'){
      const pending=op.pending;delete op.pending;void checkOAuth(pending);
    }
  }
}
function startOAuth(source,target=null){
  if(!mbAdmin()||oauth||!mailboxDirectory.oauth_configured)return;
  if(source==='manage'&&boxChanged())return mbMessage('请先保存本页修改。',true);
  const popup=window.open('about:blank','_blank','popup,width=620,height=740');
  if(!popup)return source==='write'?writeNote('请允许此网站打开 Google 授权窗口。',true):mbMessage('请允许此网站打开 Google 授权窗口。',true);
  const op=oauth={source,popup,target,previous:new Set(boxList().map(m=>m.id)),writer:write,original:write?.box,manualSender:write?.manualSender,expires:Date.now()+600000};
  $('mb-add').disabled=$('mb-authorize').disabled=true;
  $('mb-auth').classList.toggle('hidden',source!=='manage');$('mb-auth-text').textContent='请在新窗口完成 Google 授权。';
  oauthNote('等待 Google 授权，当前内容将保留。');
  if(write)renderWrite();
  void api('/review/mailboxes/oauth/start','POST',target?{mailbox_id:target.id,revision:target.revision}:{}).then(v=>{
    if(oauth!==op)return;
    const url=new URL(v.authorization_url);
    if(url.origin!=='https://accounts.google.com'||url.username||url.password||!url.pathname.startsWith('/o/oauth2/'))throw Error('Google 授权地址未通过核对。');
    if(popup.closed)throw Error('授权窗口已关闭。');
    op.expires=Date.now()+1000*(Number(v.expires_in)||600);
    popup.location.replace(url.href);
    op.timer=setInterval(()=>{if(popup.closed||Date.now()>op.expires)void checkOAuth()},1200);
  }).catch(e=>{if(op===oauth){popup.close();oauthNote(e.message,true);stopOAuth()}});
}
window.addEventListener('message',e=>{
  if(oauth&&e.origin===location.origin&&e.source===oauth.popup&&e.data?.type==='ikarao-mailbox-oauth'&&typeof e.data.ok==='boolean')void checkOAuth(e.data.ok);
});
window.addEventListener('focus',()=>{if(oauth?.timer)void checkOAuth()});
$('mb-add').onclick=()=>startOAuth('manage');
$('mb-authorize').onclick=()=>startOAuth('manage',mbEdit);
$('mb-check').onclick=()=>checkOAuth();
function writeSettings(){
  if(mailboxDirectory&&!liveBox(write?.box))return null;
  return !mailboxDirectory||boxEqual(write?.box,inbox)?settingsData:write?.preferences??null;
}
function writerChannels(){
  return !mailboxDirectory||boxEqual(write?.box,inbox)?channels:write?.capabilities??null;
}
function renderSender(){
  const w=write,select=$('write-channel');
  if(!mailboxDirectory){
    select.innerHTML='<option value="official">'+esc(outgoing()?.mailbox||'暂无可用发件账号')+'</option>';
    return;
  }
  select.replaceChildren();
  if(!liveBox(w.box))select.add(new Option(w.box?w.box.email+'（不可用）':'请选择发件邮箱',''));
  for(const box of boxList().filter(boxValid))select.add(new Option(boxName(box),box.id));
  if(mbAdmin()){
    const option=new Option('＋ 添加邮箱','__add__');
    option.disabled=!!oauth||!mailboxDirectory.oauth_configured;select.add(option);
  }
  select.value=liveBox(w.box)?w.box.id:'';
  select.title=w.draft?'此草稿已绑定发件邮箱。另写一封可选择其他邮箱。':!mailboxDirectory.oauth_configured&&mbAdmin()?'Google 授权尚未配置':'选择发件邮箱';
}
async function setWriter(box,explicit=true){
  const w=write;
  if(!w||!liveBox(box)||w.busy||w.uncertain||w.preview||w.sent||
      (w.draft||w.files.length)&&(w.box?.id!==box.id||w.box.email!==box.email))return;
  const request=++w.epoch;
  if(explicit&&writeRecord&&writeRecord.owner.box?.id!==box.id){
    if(activeSync.has(writeRecord.key)||writeRecord.creation||writeRecord.draft)return writeNote('草稿已绑定原发件邮箱。',true);
    discardRecord(writeRecord.key);writeRecord=null;
  }
  w.box=box;w.loading=true;w.preferences=null;w.capabilities=null;
  if(explicit){
    w.manualSender=(w.manualSender||0)+1;w.request=requestUUID();clearSuggestion();
  }
  if(explicit&&Object.values(newFields()).some(Boolean))captureRecord('write');
  if(!w.manualLanguage)$('write-language').value=box.reply_language||'auto';
  writeNote('正在核对发件邮箱…');renderWrite();
  try{
    const [prefs,cap]=await Promise.all([api('/review/settings','GET',undefined,box),api('/review/channels','GET',undefined,box)]);
    if(w!==write||w.epoch!==request)return;
    if(!liveBox(box)||!verifiedMailbox(cap,box.email))throw Error('发件邮箱未核实，不能保存或发送。');
    if(boxEqual(box,inbox)){
      settingsData=prefs;channels=cap;updateSend();
    }else{w.preferences=prefs;w.capabilities=cap}
    writeNote(explicit?'发件邮箱已切换，正文已保留。':'');
    if(explicit&&!writeRecord&&!w.draft&&!Object.values(newFields()).some(Boolean))restoreWrite();
  }catch(e){if(w===write&&w.epoch===request)writeNote(e.message,true)}
  finally{if(w===write&&w.epoch===request){w.loading=false;renderWrite()}}
}
$('write-channel').onchange=()=>{
  const target=$('write-channel').value;
  renderSender();
  if(write.draft||write.busy||write.files.length||write.uncertain||write.sent||write.preview)return;
  if(target==='__add__')return startOAuth('write');
  void setWriter(boxList().find(m=>m.id===target));
};
$('write-language').onchange=()=>{if(write){write.manualLanguage=true;captureRecord('write')}};

mailToolsStart=async()=>{
  const epoch=++mailSession;
  const owner=JSON.stringify([status.user?.id,isUnified()?'unified':status.mailbox]);
  if(mailOwner!==owner){
    write=null;detailCache.clear();settingsData=null;channels=null;++settingsView;
    for(const id of ['write-summary','write-final-body','write-files','write-signature','assist-result','signature-live'])$(id).textContent='';
    $('settings-signature').value='';
    if($('write-dialog').open)$('write-dialog').close();
    for(const field of ['to','cc','bcc','subject','body'])$('write-'+field).value='';
    mailOwner=owner;
  }
  personalMode=true;$('editor').classList.add('managed-editor');
  const [,available]=await Promise.allSettled([api('/review/settings').then(value=>{
    if(epoch===mailSession&&(!settingsData||value.personal.revision>=settingsData.personal.revision)){
      settingsData=value;updateSend();if(write)renderWrite();
      if($('settings-dialog').open&&!settingsPage&&!$('write-dialog').open){
        settingsBox=inbox;signaturePrefs=value;showSettingsPage();
      }
    }
    return value;
  }),api('/review/channels')]);
  if(epoch!==mailSession)return;

  channels=available.value||null;resumeJournal();
  updateSend();if($('write-dialog').open)renderWrite();
};

// New mail has independent state. A modal never rebinds the selected reply.
function verifiedMailbox(cap=channels,email=status.mailbox){
  return cap?.channels?.find(c=>c.id==='official'&&c.mailbox&&c.mailbox.toLowerCase()===email?.toLowerCase());
}
const outgoing=()=>{
  if(mailboxDirectory&&!liveBox(write?.box))return null;
  const account=verifiedMailbox(writerChannels(),write?.box?.email||status.mailbox);
  return account?.available&&account.can_compose?account:null;
};
const newFields=()=>({to:$('write-to').value.trim(),cc:$('write-cc').value.trim(),bcc:$('write-bcc').value.trim(),subject:$('write-subject').value.trim(),body:$('write-body').value});
const writeKey=()=>JSON.stringify([mailOwner,write.box?.id,write.box?.revision,outgoing()?.mailbox,newFields(),write.files.map(f=>f.id),signatureRevision(writeSettings())]);
const hasNewChanges=()=>write&&(write.busy||(!write.sent&&write.saved!==writeKey()&&(write.draft||Object.values(newFields()).some(Boolean)||write.files.length)));
window.addEventListener('beforeunload',e=>{if(storageFailures.has('write')||fileTransactions){e.preventDefault();e.returnValue=''}});
function writeNote(text,error=false){
  $('write-note').textContent=text;$('write-note').classList.toggle('error',error);
}
function renderWrite(){
  if(!write)return;
  const w=write,account=outgoing(),blocked=w.loading||!account||!signatureReady(writeSettings()),locked=w.busy||w.sent||w.uncertain;
  const reviewing=!!w.preview,canSend=account?.can_send&&status.send_enabled;
  renderSender();renderWriteCopies();
  $('write-route').textContent=w.loading?'正在读取邮箱设置…':!account?writerChannels()?.channels?.find(c=>c.id==='official')?.reason||'发件邮箱不可用，请重新核对授权。':!signatureReady(writeSettings())?'签名尚未载入，请核对设置。':!canSend?account.reason||'当前账号未开启人工发送，仅可保存草稿。':'';
  $('write-title').textContent=w.sent?'邮件已发送':reviewing?'审核新邮件':'写邮件';
  $('write-edit').classList.toggle('hidden',reviewing);
  $('write-review').classList.toggle('hidden',!reviewing);
  $('write-close').disabled=w.busy;
  for(const id of ['channel','to','cc','bcc','subject','body','language','signature-edit'])$('write-'+id).disabled=locked;
  $('write-channel').disabled=locked||!!w.draft||!!w.files.length||!!writeRecord?.creation;
  $('write-signature-edit').disabled=locked||blocked;
  $('write-assist').disabled=locked||blocked||!writerChannels()?.ai_available;
  $('write-assist').title=writerChannels()?.ai_available?'根据主题和要点生成建议':'未配置 AI 辅助';
  for(const id of ['add','save','preview'])$('write-'+id).disabled=locked||blocked;
  $('write-preview').disabled||=!canSend||!!fileTransactions;
  $('write-save').classList.add('hidden');
  $('write-preview').classList.toggle('hidden',reviewing||!!w.sent||!!w.uncertain);
  $('write-back').classList.toggle('hidden',!reviewing);$('write-back').disabled=w.busy;
  $('write-send').classList.toggle('hidden',!reviewing);
  $('write-send').disabled=locked||blocked||!canSend||!reviewing||!$('write-approved').checked;
  $('write-verify').classList.toggle('hidden',!w.uncertain);$('write-verify').disabled=w.busy;
  $('write-reset').classList.toggle('hidden',!w.sent&&(!w.draft||hasNewChanges()||reviewing||w.uncertain));
  $('assist-panel').classList.toggle('hidden',!w.suggestion||locked);
  $('write-files').innerHTML=w.files.map(f=>'<button type="button" class="button subtle" data-write-remove="'+esc(f.id)+'" title="移除附件">'+esc(f.filename)+' ×</button>').join('');
  $('write-files').querySelectorAll('button').forEach(b=>{
    b.disabled=locked||blocked;
    b.onclick=()=>writeAction(async current=>{
      if(current.files.find(f=>f.id===b.dataset.writeRemove)?.local)await fileStorage('delete',b.dataset.writeRemove);
      else void api('/review/uploads/'+encodeURIComponent(b.dataset.writeRemove),'DELETE',undefined,current.box,status.user?.id).catch(()=>{});
      current.files=current.files.filter(f=>f.id!==b.dataset.writeRemove);captureRecord('write');
    });
  });
  showSignature($('write-signature'),$('write-body').value);
}
function clearSuggestion(){
  if(write)write.suggestion=null;
  $('assist-result').textContent='';$('assist-panel').classList.add('hidden');
}
function renderWriteCopies(){
  for(const k of copyFields){
    const expanded=!!write?.expanded?.[k],button=$('write-'+k+'-toggle');
    $('write-'+k+'-row').classList.toggle('hidden',!expanded);
    button.textContent=copyLabel(k,$('write-'+k).value);
    button.setAttribute('aria-expanded',String(expanded));
  }
}
for(const k of copyFields)$('write-'+k+'-toggle').onclick=()=>{
  if(!write)return;
  write.expanded??={};write.expanded[k]=!write.expanded[k];renderWriteCopies();
  if(write.expanded[k])$('write-'+k).focus();
};
function resetWrite(){
  writeRecord=null;
  for(const id of ['to','cc','bcc','subject','body','file'])$('write-'+id).value='';
  $('write-language').innerHTML=$('reply-language').innerHTML;
  const first=$('write-language').options[0];first.removeAttribute('id');first.textContent='自动识别';$('write-language').value='auto';
  write={request:requestUUID(),files:[],draft:null,box:inbox,epoch:0};
  if(inbox?.reply_language)$('write-language').value=inbox.reply_language;
  write.saved=writeKey();clearSuggestion();writeNote('');renderWrite();
}
$('write-reset').onclick=()=>{if(write&&!write.busy&&!write.uncertain&&(!hasNewChanges()||write.sent))resetWrite()};
$('new-mail').onclick=async()=>{
  if(demo)return notify('演示模式未连接发件邮箱。');
  if(!mailOwner&&currentBox())await mailToolsStart();
  if(!write){resetWrite();restoreWrite()}
  $('write-dialog').showModal();renderWrite();
  if(mailboxDirectory){try{await refreshBoxes()}catch(e){writeNote(e.message,true)}}
  if(currentBox()&&(!channels||!signatureReady()))await mailToolsStart();
  if($('write-dialog').open)$('write-to').focus();
};
function closeWrite(){
  if(!write||write.busy)return;
  if(write.preview){backToWrite();return}
  $('write-dialog').close();
}
$('write-close').onclick=closeWrite;
$('write-dialog').addEventListener('cancel',event=>{event.preventDefault();closeWrite()});
$('write-edit').addEventListener('input',()=>{
  if(!write||write.busy)return;
  renderWriteCopies();clearSuggestion();captureRecord('write');showSignature($('write-signature'),$('write-body').value);
  $('write-reset').classList.add('hidden');
});
async function writeAction(work,onFailure){
  const current=write;
  if(!current||fileTransactions||current.busy||current.loading)return;
  const fail=e=>{if(write===current){writeNote(e.message,true);onFailure?.(e)}};
  if(mailboxDirectory&&!liveBox(current.box))return fail(Error('发件邮箱不可用。'));
  current.busy=true;writeNote('正在处理…');renderWrite();
  try{await work(current)}
  catch(error){fail(error)}
  finally{current.busy=false;if(write===current)renderWrite()}
}
$('write-assist').onclick=()=>writeAction(async w=>{
  const {subject,body}=newFields();
  if(!subject&&!body.trim())throw Error('请先填写主题或写信要点。');
  const result=await api('/review/compose/assist','POST',{subject,body,reply_language:$('write-language').value,confirmed:true},w.box);
  if(write!==w)return;
  w.suggestion=draftText(result);$('assist-result').textContent=w.suggestion;writeNote('请核对建议，原文尚未更改。');
});
$('assist-keep').onclick=()=>{clearSuggestion();writeNote('已保留原文')};
$('assist-use').onclick=()=>{
  if(!write?.suggestion||write.busy)return;
  $('write-body').value=write.suggestion;$('write-body').dispatchEvent(new Event('input',{bubbles:true}));
};
function checkWrite(requireText){
  const fields=newFields();
  if(write.loading||!outgoing()||!signatureReady(writeSettings()))throw Error('发件账号或签名设置尚未核实。');
  if(!fields.to||!fields.subject||!$('write-to').checkValidity()||copyFields.some(k=>!$('write-'+k).checkValidity()))throw Error('请核对收件人、抄送、密送和主题。');
  if(requireText&&!fields.body.trim())throw Error('请先填写正文。');
  return fields;
}
async function ensureNewDraft(w,fields){
  if(w.draft)return false;
  const result=await featureRequest('/review/compose/drafts','POST',{...fields,...signatureRevision(writeSettings()),channel:'official',request_id:w.request,confirmed:true},w.box);
  const draft=result.draft;
  if(write!==w||!draft?.new_mail||!draft.id||!draft.revision||draft.outgoing_channel&&draft.outgoing_channel!=='official')throw Error('未核实新邮件草稿，请检查草稿箱。');
  w.draft=draft;
  if(copyFields.some(k=>!sameAddresses(draft[k],fields[k])))throw Error('草稿抄送或密送未核实，请保留当前内容并重新保存。');
  w.saved=writeKey();return true;
}
function writePayload(w,fields){
  return {...fields,...signatureRevision(writeSettings()),revision:w.draft.revision,thread_revision:w.draft.thread_revision,
    upload_ids:w.files.map(f=>f.id),tracking:!!w.draft.tracking_enabled,body_mode:'reply'};
}
const newPath=w=>'/review/drafts/'+encodeURIComponent(w.draft.id);
$('write-save').onclick=()=>{if(write&&!write.busy&&captureRecord('write'))scheduleRecord(writeRecord.key,0)};
$('write-add').onclick=()=>{try{checkWrite(false);$('write-file').click()}catch(e){
  writeNote(e.message,true);callReportFailure(e,'上传附件失败',{actionKey:'upload'});
}};
$('write-file').accept=$('upload-input').accept;
$('write-file').onchange=()=>{
  const list=Array.from($('write-file').files);$('write-file').value='';
  if(!list.length)return;
  void queueFiles('write',list);
};
$('write-preview').onclick=()=>writeAction(w=>callButtonLoading('write-preview','预览中…',async()=>{
  if(writeRecord?.paused||w.files.some(f=>f.local))throw Error('本机草稿或附件尚未核实，请先核对同步状态。');
  if(writeRecord&&activeSync.has(writeRecord.key))await activeSync.get(writeRecord.key);
  const fields=checkWrite(true);
  if(!outgoing().can_send||!status.send_enabled)throw Error('当前邮箱未启用人工发送。');
  await ensureNewDraft(w,fields);
  const value=await featureRequest(newPath(w)+'/prepare-send','POST',writePayload(w,fields),w.box);
  const d=value.draft;
  const addresses=value=>String(value||'').split(',').map(v=>v.trim().toLowerCase()).join(',');
  if(write!==w||!value.token||d?.id!==w.draft.id||d.thread_id!==w.draft.thread_id||value.mailbox!==outgoing().mailbox||
    addresses(d.to)!==addresses(fields.to)||addresses(d.cc)!==addresses(fields.cc)||addresses(d.bcc)!==addresses(fields.bcc)||d.subject!==fields.subject||!d.reply_body)throw Error('未能核实审核内容，请重新预览。');
  w.preview={token:value.token,key:writeKey()};$('write-approved').checked=false;
  $('write-summary').textContent=['发件账号　'+value.mailbox,'收件人 To　'+d.to,'抄送 Cc　'+(d.cc||'无'),'密送 Bcc　'+(d.bcc||'无'),'主题　'+d.subject,
    '附件　'+((d.attachments||[]).map(f=>f.filename).join('、')||'无')].join('\n');
  $('write-final-body').textContent=d.reply_body;$('write-content').scrollTop=0;writeNote('请核对最终正文和签名。');
  callClearFailure('write');
}),e=>callReportFailure(e,'预览新邮件失败',{actionKey:'write'}));
function backToWrite(){
  const token=write?.preview?.token;if(!token||write.busy)return;
  write.preview=null;writeNote('');renderWrite();
  void api('/review/send-previews/'+encodeURIComponent(token),'DELETE',undefined,write.box).catch(()=>{});
}
$('write-back').onclick=backToWrite;
$('write-approved').onchange=renderWrite;
function writeOutcome(w,state){
  terminalRecord(writeRecord,state);
  w.sent=state==='sent';w.uncertain=!w.sent&&!['expired','blocked','forbidden','changed'].includes(state);
  writeNote(deliveryText[state]||deliveryText.unknown,!w.sent);
}
$('write-send').onclick=()=>{
  if(!write?.preview||write.busy||!$('write-approved').checked)return;
  const report=e=>callReportFailure(e,'发送新邮件失败',{actionKey:'write'});
  return writeAction(w=>callButtonLoading('write-send','发送中…',async()=>{
    const preview=w.preview;w.preview=null;$('write-approved').checked=false;
    if(preview.key!==writeKey()||!outgoing()?.can_send||!status.send_enabled)throw Error('内容已更改，请重新审核。');
    terminalRecord(writeRecord,'sending');
    try{
      const result=await featureRequest(newPath(w)+'/send','POST',{token:preview.token,confirmed:true},w.box);
      if(write!==w)return;
      if(result?.status!=='sent')throw Error(deliveryText.unknown);
      writeOutcome(w,'sent');callClearFailure('write');
    }catch(e){
      if(write===w){writeOutcome(w,e.sendState||'unknown');report(e)}
    }
  }),report);
};
$('write-verify').onclick=()=>writeAction(async w=>{
  const result=await api(newPath(w)+'/send-status','GET',undefined,w.box);
  if(write!==w)return;
  writeOutcome(w,['sent','blocked'].includes(result.state)?result.state:'unknown');
  if(result.state==='sent')callClearFailure('write');
});

// Settings writes use the revision returned for the selected scope.
let settingsPage='',settingsView=0,settingsWrite=null,settingsBox=null,signaturePrefs=null;
function trackingDefault(scope){
  return settingsData[scope].tracking_default??settingsData.company.tracking_default??true;
}
function showSettingsPage(page=''){
  ++settingsView;settingsPage=page;
  $('directory-home').classList.toggle('hidden',!!page);
  $('directory-child').classList.toggle('hidden',page!=='tracking'&&page!=='signature');
  $('signature-fields').classList.toggle('hidden',page!=='signature');$('track-fields').classList.toggle('hidden',page!=='tracking');
  $('settings-save').textContent=page==='signature'?'保存签名':'保存';
  $('learning-center').classList.toggle('hidden',page!=='learning');
  $('social-settings').classList.toggle('hidden',page!=='social');
  $('directory-title').textContent=page==='social'?'Meta 连接':page==='learning'?'学习中心':page==='signature'?'邮件签名':page?'邮件打开追踪':'工作台设置';
  const back=$('settings-back');back.title=page?'返回工作台设置':'返回当前邮件';back.setAttribute('aria-label',back.title);
  const admin=status.user?.role==='admin';
  $('settings-admin-group').classList.toggle('hidden',!admin);
  $('to-mailboxes').classList.toggle('hidden',!mbAdmin());
  for(const id of ['to-signature','to-tracking'])$(id).disabled=!currentBox()||!settingsData;
  for(const id of ['to-learning','settings-knowledge'])$(id).disabled=!currentBox();
  $('settings-knowledge').classList.toggle('hidden',!admin);$('manage-users').classList.toggle('hidden',!admin);
  $('settings-scope-row').classList.toggle('hidden',!admin||page==='signature');
  $('settings-scope').value='personal';$('settings-scope').querySelector('[value="company"]').disabled=!admin;
  setSettingsSaving(false);
  if(page){
    if(page==='social'){
      const version=settingsView,panel=$('social-settings');
      panel.textContent='正在读取连接状态…';
      api('/review/social/status','GET',undefined,null,status.user?.id).then(data=>{
        if(version!==settingsView||!$('settings-dialog').open)return;
        panel.replaceChildren();
        for(const [key,label] of Object.entries(socialNames)){
          const channel=data.channels?.[key],heading=document.createElement('h3'),line=document.createElement('p');
          heading.textContent=label;
          line.textContent=!channel?'状态未知':!channel.asset_configured?'未配置渠道资产。':[
            '已配置渠道资产',channel.inbound_verified?'已收到消息':'尚未收到消息',
            channel.reply_verified?'已有回复回执':channel.reply_configured?'已配置回复，尚未收到回执':'未配置回复',
            ({subscribed:'已核实订阅',not_subscribed:'未订阅'})[channel.subscription_status]||'订阅状态待核实'
          ].filter(Boolean).join(' · ');
          panel.append(heading,line);
        }
      }).catch(e=>{if(version===settingsView)panel.textContent=e.message});
    }else if(page==='learning'){ $('learn-filter').value='all';loadLearningCenter(0) }else fillSettings();
    back.focus();
  }else{
    $('signature-state').textContent=!currentBox()?'邮箱不可用':!settingsData?'正在核对…':settingsData.personal.signature_configured===false?'邮箱默认':settingsData.personal.signature?'已启用':'已留空';
    $('to-tracking-summary').textContent=!currentBox()||!settingsData?'':trackingDefault('personal')?'已开启':'已关闭';
  }
}
async function openSettings(page=''){
  if(demo)return notify('演示不保存设置');
  const version=++settingsView;
  try{
    if(settingsWrite)await settingsWrite.catch(()=>{});
    const fromWrite=page==='signature'&&$('write-dialog').open;
    settingsBox=fromWrite?write.box:inbox;
    const data=mailboxDirectory&&!liveBox(settingsBox)?null:await api('/review/settings','GET',undefined,settingsBox);
    if(version!==settingsView)return;
    signaturePrefs=data;
    if(fromWrite&&mailboxDirectory&&!boxEqual(settingsBox,inbox))write.preferences=data;
    else settingsData=data;
    updateSend();if(write)renderWrite();showSettingsPage(page==='signature'?page:'');$('settings-dialog').showModal();$('open-settings').setAttribute('aria-expanded','true');
  }catch(e){if(version!==settingsView)return;
    if(socialTab(tab)&&!page){settingsData=null;showSettingsPage();$('settings-dialog').showModal();$('open-settings').setAttribute('aria-expanded','true')}
    else notify(e.message);
  }
}
function signaturePreview(){
  const sig=$('settings-signature').value;
  const body=$('write-dialog').open?$('write-body').value:$('editor').value;
  const tail=body.trimEnd().split('\n').slice(-2).join('\n')||'邮件正文';
  $('signature-live').textContent=tail+(sig&&sig!==body&&!body.endsWith('\n\n'+sig)?'\n\n'+sig:'');
}
$('settings-signature').oninput=signaturePreview;
$('to-signature').onclick=()=>showSettingsPage('signature');
$('edit-signature').onclick=$('write-signature-edit').onclick=()=>openSettings('signature');
function fillSettings(){
  if(settingsPage==='signature'){
    const active=signaturePrefs?.personal;
    $('settings-signature').value=active?.signature??'';
    $('signature-origin').classList.toggle('hidden',!settingsBox);
    $('signature-origin').textContent=[settingsBox?.email,active?.signature_configured===false?'当前使用邮箱默认签名':'个人签名'].filter(Boolean).join(' · ');
    $('settings-error').textContent='';signaturePreview();return;
  }

  const scope=$('settings-scope').value;
  $('settings-tracking').checked=trackingDefault(scope);
  $('settings-error').textContent='';
}
function settingsBack(){
  if(!settingsPage||$('write-dialog').open&&mailboxDirectory&&!boxEqual(settingsBox,inbox)){$('settings-dialog').close();return}
  const link=$('to-'+settingsPage);showSettingsPage();link.focus();
}
$('open-settings').onclick=openSettings;
$('to-social').onclick=()=>showSettingsPage('social');
$('to-learning').onclick=()=>showSettingsPage('learning');
$('to-tracking').onclick=()=>showSettingsPage('tracking');
$('settings-scope').onchange=fillSettings;
$('settings-dialog').addEventListener('close',()=>$('open-settings').setAttribute('aria-expanded',String($('settings-dialog').open)));
$('settings-dialog').addEventListener('cancel',event=>{if(settingsWrite){event.preventDefault();return}if(settingsPage&&!settingsWrite){event.preventDefault();settingsBack()}});
$('settings-back').onclick=settingsBack;$('settings-close').onclick=()=>$('settings-dialog').close();
for(const [exit,back] of [['knowledge-exit','knowledge-close'],['team-exit','close-accounts']]){
  $(exit).onclick=()=>{$(back).click();$('settings-dialog').close()};
}
function setSettingsSaving(saving){
  for(const id of ['settings-back','settings-save','settings-scope','settings-tracking','settings-signature','settings-close'])$(id).disabled=saving;
}
$('settings-save').onclick=async()=>{
  if(!['signature','tracking'].includes(settingsPage)||settingsWrite)return;
  const signing=settingsPage==='signature';
  const version=settingsView,scope=$('settings-scope').value;
  const payload=signing?{scope:'personal',section:'signature',revision:signaturePrefs.personal.revision,signature:$('settings-signature').value}:{scope,section:'tracking',revision:settingsData[scope].revision,tracking_default:$('settings-tracking').checked};
  $('settings-error').textContent='';setSettingsSaving(true);
  try{
    settingsWrite=api('/review/settings','PUT',payload,settingsBox);const updated=await settingsWrite;
    if(version!==settingsView||!$('settings-dialog').open)return;
    signaturePrefs=updated;
    if(mailboxDirectory&&signing){
      // A personal signature is shared, but tracking and channel settings are scoped.
      const sync=prefs=>prefs&&({...prefs,personal:{...prefs.personal,signature:updated.personal.signature,
        signature_configured:updated.personal.signature_configured,revision:updated.personal.revision}});
      if(write?.preferences)write.preferences=sync(write.preferences);
      settingsData=sync(settingsData);
    }
    if(mailboxDirectory&&!boxEqual(settingsBox,inbox)){if(write&&boxEqual(settingsBox,write.box))write.preferences=updated}
    else settingsData=updated;
    updateSend();if(write)renderWrite();settingsBack();notify(signing?'邮件签名已保存':'邮件打开追踪设置已保存');
  }catch(e){if(version===settingsView)$('settings-error').textContent=e.message}
  finally{settingsWrite=null;if(version===settingsView)setSettingsSaving(false)}
};

// Optional, post-send learning. No request here participates in drafting or sending.
const learningApi='/review/learning';
const outcomeNames={resolved:'已解决',partial:'部分解决',unresolved:'未解决',unknown:'结果未知'};
const gradeNames={excellent:'优秀',average:'一般',needs_improvement:'需改进',unknown:'证据不足'};
const intentNames={microphone:'麦克风',charging:'充电与开机',delivery:'物流',damage:'设备损坏',missing_parts:'缺少配件',
  playback:'播放',safety:'安全问题',pickup_exception:'取件异常',return_status:'退换进度',refund:'退款或取消',return_packing:'退货包装',
  accessory_purchase:'购买配件',device_registration:'设备注册',membership:'会员服务',software_update:'软件更新',resolved:'问题已解决',general:'一般咨询'};
const stateNames={pending:'待审核',approved:'已采纳',rejected:'已驳回',revoked:'已撤销'};
const factors={intent:['回应完整','遗漏诉求'],rounds:['没有可避免的追问','有可避免的追问'],accuracy:['事实准确','事实有误'],emotion:['回应客户情绪','未回应情绪'],tone:['语气合适','语气不当']};
const percent=n=>Number.isFinite(n)&&n>=0&&n<=1?(n*100).toLocaleString('zh-CN',{maximumFractionDigits:1})+'%':'—';
const centerActor=()=>JSON.stringify([status.mailbox,status.user?.id,status.user?.role]);
function learningError(e){
  return ({401:'请重新登录后再试。',403:'当前账号无权执行此操作。',404:e.message||'没有可关联的已发送记录。',409:'记录已更新，请重新读取后再操作。',503:'学习服务暂不可用，请稍后重试。'})[e.status]||e.message;
}
function centerOverview(s){
  return '<div class="learn-stats">'+[['评价目标',s.total],['已知结果解决率',s.known?percent(s.resolved_rate):'—'],['结果未知',s.unknown]]
    .map(([title,n])=>'<div><span>'+title+'</span><strong>'+esc(n)+'</strong></div>').join('')+'</div>'+
    '<p class="learn-caption">'+(s.total?'已解决 '+esc(s.resolved)+' / 已知 '+esc(s.known)+'，未知结果不计入解决率。':'暂无评价。可在邮件的「处理详情」中评价已发送的回复。')+
    ' 待审核 '+esc(s.pending)+' · 已采纳 '+esc(s.approved)+' · 需改进 '+esc(s.needs_improvement)+'</p>';
}
function versionReport(records,total){
  if(!records.length)return '';
  const groups=new Map();
  for(const r of records){
    const key=[r.rules_version||'版本未知',r.model,Number.isInteger(r.ranking_version)?'排序 v'+r.ranking_version:''].filter(Boolean).join(' · ');
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(r);
  }
  const rows=Array.from(groups,([label,group])=>{
    const known=group.filter(r=>['resolved','partial','unresolved'].includes(r.outcome));
    const rounds=group.filter(r=>typeof r.metrics?.rounds==='boolean');
    const edits=group.filter(r=>Number.isFinite(r.edit_ratio));
    return '<tr><td>'+esc(label)+'</td><td>'+group.length+'</td><td>'+percent(known.filter(r=>r.outcome==='resolved').length/known.length)+'</td><td>'+
      (group.length-known.length)+'</td><td>'+(rounds.length?rounds.filter(r=>!r.metrics.rounds).length+' / '+rounds.length:'—')+'</td><td>'+
      percent(edits.reduce((sum,r)=>sum+r.edit_ratio,0)/edits.length)+'</td></tr>';
  }).join('');
  return '<details open><summary>版本对比 · '+(records.length<total?'当前页':'当前筛选')+' '+records.length+' 个目标</summary><div class="learn-table"><table><thead><tr><th>规则 / 模型</th><th>样本</th><th>解决率</th><th>未知</th><th>可避免追问</th><th>平均人工改写</th></tr></thead><tbody>'+rows+
    '</tbody></table></div><p class="learn-caption">追问分母仅含已评价项。改写比例只统计可比较的原稿和定稿。— 表示暂无依据。</p></details>';
}
function caseRow(r,index,reviewer){
  const problems=Object.entries(factors).filter(([k])=>r.metrics?.[k]===false).map(([,v])=>v[1]);
  if(r.critical_error)problems.unshift('严重错误');
  if(r.outcome==='unresolved'&&!problems.length)problems.push('问题尚未解决，未记录具体原因');
  const eligible=!r.critical_error&&['excellent','needs_improvement'].includes(r.rating)&&r.outcome!=='unknown'&&!['general','safety','resolved'].includes(r.intent);
  const button=(action,title)=>'<button type="button" class="button '+(action==='approve'?'primary':'')+'" data-review-action="'+action+'" data-index="'+index+'">'+title+'</button>';
  const actions=!reviewer?'':r.status==='approved'?button('revoke','撤销采纳'):r.status==='pending'?
    button('reject','驳回')+(eligible?button('approve',r.kind==='avoid'?'采纳为避错经验':'采纳经验'):''):'';
  return '<article class="learn-row"><div class="learn-bar"><strong>'+esc(gradeNames[r.rating]||'待核对')+' · '+esc(outcomeNames[r.outcome]||'结果未知')+'</strong><span class="learn-status">'+esc(stateNames[r.status])+'</span></div>'+
    '<p class="learn-caption">'+esc(date(r.updated_at))+' · 目标 '+esc(r.goal)+' · '+esc(intentNames[r.intent]||r.intent)+' · '+esc(r.rules_version||'版本未知')+' · 人工改写 '+percent(r.edit_ratio)+'</p>'+
    (problems.length?'<p class="learn-reason">'+esc(problems.join('、'))+'</p>':'')+
    (r.guidance?'<p>'+esc(r.kind==='avoid'?'避错建议':'处理建议')+' · '+esc(r.guidance)+'</p>':'')+
    (r.status==='pending'&&!eligible?'<p class="learn-caption">该评价不满足采纳条件，仅供复核。</p>':'')+
    '<div class="learn-decisions">'+actions+'</div></article>';
}
let centerPage=null;
function liveCenter(ctx){
  return ctx===centerPage&&ctx.version===settingsView&&settingsPage==='learning'&&$('settings-dialog').open&&ctx.actor===centerActor();
}
async function loadLearningCenter(offset=0){
  const ctx=centerPage={version:settingsView,actor:centerActor(),offset,filter:$('learn-filter').value};
  $('learn-message').textContent='正在读取评价…';$('learn-pages').classList.add('hidden');
  $('learn-overview').innerHTML='';$('learn-records').innerHTML='';$('learn-refresh').disabled=false;$('learn-filter').disabled=false;
  try{
    const [summary,list]=await Promise.all([api(learningApi+'/summary'),api(learningApi+'/cases?status='+ctx.filter+'&offset='+offset+'&limit=25')]);
    if(!liveCenter(ctx))return;
    if(!list.records.length&&offset>0)return loadLearningCenter(Math.max(0,offset-25));
    ctx.review=summary.can_review===true&&status.user?.role==='admin';ctx.records=list.records;
    $('learn-overview').innerHTML=centerOverview(summary)+versionReport(ctx.records,list.total);
    $('learn-message').textContent=ctx.review?'':'当前账号可查看和评价，案例由管理员审核。';
    $('learn-records').innerHTML=ctx.records.map((r,i)=>caseRow(r,i,ctx.review)).join('')||'<p class="learn-caption">此筛选下暂无案例。</p>';
    $('learn-pages').classList.toggle('hidden',list.total<=25);
    $('learn-prev').disabled=!offset;$('learn-next').disabled=offset+ctx.records.length>=list.total;
    $('learn-count').textContent=(offset+1)+'–'+(offset+ctx.records.length)+' / '+list.total;
    $('learning-center').scrollTop=0;
  }catch(e){if(liveCenter(ctx))$('learn-message').textContent=learningError(e)}
}
$('learn-filter').onchange=()=>loadLearningCenter();
$('learn-prev').onclick=()=>loadLearningCenter(Math.max(0,centerPage.offset-25));
$('learn-next').onclick=()=>loadLearningCenter(centerPage.offset+25);
$('learn-refresh').onclick=()=>loadLearningCenter(centerPage?.offset||0);
$('learn-records').onclick=async event=>{
  const b=event.target.closest('[data-review-action]'),ctx=centerPage;
  if(!b||!ctx||!liveCenter(ctx)||!ctx.review||ctx.saving||status.user?.role!=='admin')return;
  const row=ctx.records[b.dataset.index],action=b.dataset.reviewAction;
  if(!row||!['approve','reject','revoke'].includes(action))return;
  ctx.saving=true;
  $('learning-center').querySelectorAll('button,select').forEach(el=>el.disabled=true);
  $('learn-message').textContent='正在保存审核结果…';
  try{
    await api(learningApi+'/cases/'+encodeURIComponent(row.id)+'/review','POST',{action,revision:row.revision});
    if(liveCenter(ctx)){await loadLearningCenter(ctx.offset);$('learn-refresh').focus()}
  }catch(e){
    if(!liveCenter(ctx))return;
    $('learn-message').textContent=learningError(e)+' 请刷新案例列表。';
    $('learn-refresh').disabled=false;$('learn-filter').disabled=false;$('learn-refresh').focus();
  }
};

// Only a specific archived "sent" event can open this structured evaluation.
let feedbackState=null;
const feedbackCurrent=ctx=>ctx&&feedbackState===ctx&&ctx.epoch===opening&&ctx.actor===centerActor()&&
  selected?.thread_id===ctx.thread&&$('reply-feedback').open;
$('feedback-metrics').innerHTML=Object.entries(factors).map(([k,[label]])=>'<label>'+label+'<select id="metric-'+k+'"><option value="">未评价</option><option value="true">是</option><option value="false">否</option></select></label>').join('');
function feedbackData(){
  const metric=k=>$(k).value===''?null:$(k).value==='true';
  return {outcome:$('feedback-outcome').value,critical_error:metric('feedback-critical'),
    metrics:Object.fromEntries(Object.keys(factors).map(k=>[k,metric('metric-'+k)]))};
}
function checkFeedback(){
  const ctx=feedbackState;
  if(!feedbackCurrent(ctx)||!ctx.records||ctx.saving)return;
  const data=feedbackData();
  $('feedback-save').disabled=!$('feedback-goal').checkValidity()||ctx.goal!==$('feedback-goal').valueAsNumber||data.critical_error===null||
    (ctx.record&&JSON.stringify(data)===ctx.baseline);
}
function fillFeedback(ctx){
  ctx.goal=$('feedback-goal').valueAsNumber;
  const r=ctx.record=ctx.records.find(r=>r.goal===ctx.goal);
  $('feedback-outcome').value=r?.outcome||'unknown';
  $('feedback-critical').value=String(r?.critical_error??'');
  for(const k of Object.keys(factors))$('metric-'+k).value=String(r?.metrics?.[k]??'');
  ctx.baseline=JSON.stringify(feedbackData());
  $('feedback-message').textContent=!Number.isInteger(ctx.goal)||ctx.goal<1||ctx.goal>100?'请填写 1 至 100 的目标编号。':
    r?(stateNames[r.status]+' · 修改后将重新进入待审核。'):'';
  checkFeedback();
}
async function readFeedback(ctx){
  // Clear the last dialog's values before the network round trip, including failed reads.
  for(const select of $('feedback-fields').querySelectorAll('select'))select.selectedIndex=0;
  ctx.records=null;$('feedback-fields').disabled=true;$('feedback-save').disabled=true;
  $('feedback-reload').classList.add('hidden');$('feedback-message').textContent='正在读取已有评价…';
  try{
    const list=await api(learningApi+'/cases?'+new URLSearchParams({thread_id:ctx.thread,draft_id:ctx.draft,limit:100}));
    if(!feedbackCurrent(ctx))return;
    if(!list.records.every(r=>r.thread_id===ctx.thread&&r.draft_id===ctx.draft)||list.total!==list.records.length)
      throw Error('评价与当前回复不匹配，请重新读取。');
    ctx.records=list.records;$('feedback-fields').disabled=false;fillFeedback(ctx);
  }catch(e){if(feedbackCurrent(ctx)){$('feedback-message').textContent=learningError(e);$('feedback-reload').classList.remove('hidden')}}
}
$('details-history').addEventListener('click',event=>{
  const b=event.target.closest('[data-evaluate]');
  if(!b||!selected?.thread_id||demo||$('reply-feedback').open)return;
  const ctx=feedbackState={thread:selected.thread_id,draft:b.dataset.evaluate,epoch:opening,actor:centerActor()};
  $('feedback-goal').value='1';$('feedback-context').textContent='发送时间 · '+date(Number(b.dataset.sentAt));
  $('reply-feedback').showModal();readFeedback(ctx);
});
$('feedback-close').onclick=()=>$('reply-feedback').close();
$('feedback-fields').oninput=checkFeedback;
$('feedback-goal').onchange=()=>{if(feedbackState?.records)fillFeedback(feedbackState)};
$('feedback-reload').onclick=()=>{if(feedbackCurrent(feedbackState))readFeedback(feedbackState)};
$('feedback-save').onclick=async()=>{
  const ctx=feedbackState;
  if(!feedbackCurrent(ctx)||ctx.saving||!ctx.records||$('feedback-save').disabled||!$('feedback-goal').checkValidity()||
      ctx.goal!==$('feedback-goal').valueAsNumber)return;
  const data=feedbackData();
  if(data.critical_error===null||ctx.record&&JSON.stringify(data)===ctx.baseline)return;
  const payload={thread_id:ctx.thread,draft_id:ctx.draft,goal:ctx.goal,...data};
  if(ctx.record)payload.revision=ctx.record.revision;
  ctx.saving=true;$('feedback-fields').disabled=true;$('feedback-save').disabled=true;$('feedback-message').textContent='正在保存…';
  try{
    const saved=await api(learningApi+'/feedback','POST',payload);
    if(!feedbackCurrent(ctx))return;
    if(saved.thread_id!==ctx.thread||saved.draft_id!==ctx.draft||saved.goal!==ctx.goal)throw Error('无法核对保存结果，请重新读取。');
    ctx.records=ctx.records.filter(r=>r.goal!==ctx.goal).concat(saved);
    ctx.saving=false;$('feedback-fields').disabled=false;fillFeedback(ctx);
    $('feedback-message').textContent='评价已保存 · '+(gradeNames[saved.rating]||'待复核')+' · 待审核';
  }catch(e){
    if(!feedbackCurrent(ctx))return;
    ctx.saving=false;ctx.records=null;$('feedback-message').textContent=learningError(e);
    $('feedback-reload').classList.remove('hidden');
  }
};

// Regeneration runs as an inspectable background job, independent of HTTP timeouts.
$('reply-language').addEventListener('change',()=>{
  if(!rewriteSnapshot||rewriteSnapshot.language===$('reply-language').value)return;
  rewriteSnapshot=null;rewritePending=false;rewriteResult=null;
  $('view-rewrite').classList.add('hidden');
  if($('rewrite-preview').open)$('rewrite-preview').close();
  markChanged();
});
function sameRewrite(snapshot){
  return !!snapshot&&!selected?.stale&&!dispositionBusy&&rewriteSnapshot===snapshot&&
    snapshot.mailbox===(inbox?.id??null)&&selected?.thread_id===snapshot.draft.thread_id&&latestMessageId(selected)===snapshot.message&&
    selected?.id===snapshot.draft.id&&selected?.revision===snapshot.draft.revision&&
    snapshot.language===($('reply-language').value||'auto');
}
async function waitRewrite(job,snapshot){
  for(let i=0;i<700&&sameRewrite(snapshot);i++){
    const value=await api('/review/rewrite-jobs/'+encodeURIComponent(job.id));
    if(!sameRewrite(snapshot))return null;
    if(value.result?.attachment_readings)updateIncomingReadings({...snapshot.draft,attachment_readings:value.result.attachment_readings});
    $('save-state').textContent=value.stage||'正在起草…';
    if(value.status==='complete')return value.result;
    if(value.status==='failed')throw Error(value.error||value.stage);
    await new Promise(resolve=>setTimeout(resolve,1000));
  }
  if(sameRewrite(snapshot))throw Error('任务仍在处理中，可稍后查看。');
  return null;
}
function compareRewrite(){
  if(!rewriteResult||!rewriteSnapshot||!sameRewrite(rewriteSnapshot))return;
  $('rewrite-old').textContent=$('editor').value;$('rewrite-new').textContent=draftText(rewriteResult);
  $('view-rewrite').classList.add('hidden');$('rewrite-preview').showModal();
}
$('view-rewrite').onclick=compareRewrite;
$('language-rewrite').onclick=()=>{if(!$('rewrite').disabled)$('rewrite').click()};
$('rewrite').onclick=async()=>{
  if(demo)return notify('演示不会调用模型');
  if(selected?.storedReview&&!(await bindStoredTools()))return;
  if(!selected?.revision||editorLocked()||rewritePending||composerLoading||composerFailed)return;
  // Browser form restoration must not turn an automatic follow into a manual override.
  selectDraftLanguage(selected);
  const snapshot={draft:selected,mailbox:inbox?.id??null,body:$('editor').value,message:latestMessageId(selected),language:$('reply-language').value||'auto'};
  rewriteSnapshot=snapshot;rewriteResult=null;rewritePending=true;updateSend();
  $('view-rewrite').classList.add('hidden');$('save-state').textContent='正在重新起草，可继续编辑正文…';
  try{
    const job=await api('/review/drafts/'+encodeURIComponent(selected.id)+'/rewrite-jobs','POST',{revision:selected.revision,reply_language:snapshot.language,confirmed:true});
    const result=await waitRewrite(job,snapshot);
    if(!result||!sameRewrite(snapshot))return;
    const expected=snapshot.language==='auto'?snapshot.draft.customer_language||result.customer_language:snapshot.language;
    if(result.language_mismatch===true||(expected&&result.target_reply_language&&result.target_reply_language!==expected))
      throw Error('回复语言未通过核对，原文已保留。');
    if(result.customer_language){selected.customer_language=result.customer_language;selectDraftLanguage(selected)}
    rewriteResult=result;$('save-state').textContent='新回复已生成，可比较后采用';
    if($('editor').value===snapshot.body&&!busy&&!document.querySelector('dialog[open]')?.open)compareRewrite();
    else $('view-rewrite').classList.remove('hidden');
  }catch(e){flagDisposition(e,snapshot.draft);if(sameRewrite(snapshot)){$('save-state').textContent='重新起草失败：'+e.message;$('save-state').classList.add('error')}}
  finally{if(rewriteSnapshot===snapshot){rewritePending=false;updateSend()}}
};
$('rewrite-keep').onclick=()=>{$('rewrite-preview').close();rewriteResult=null;markChanged()};
$('rewrite-apply').onclick=()=>{
  if(!rewriteResult||!sameRewrite(rewriteSnapshot)){$('rewrite-preview').close();return notify('当前邮件已切换，未替换正文。')}
  $('editor').value=draftText(rewriteResult);selected={...selected,evidence:rewriteResult.evidence,learning_references:rewriteResult.learning_references,rag_status:rewriteResult.rag_status,...Object.fromEntries(['image_evidence','knowledge_references','knowledge_status','knowledge_models','knowledge_requires_version','erp_evidence','erp_status','support_plan','reviewed_preview_id'].map(k=>[k,rewriteResult[k]])),internal_summary:rewriteResult.internal_summary,attachment_readings:rewriteResult.attachment_readings};
  selected.checkedRewriteApplied=true;
  showQuality({...selected,...rewriteResult},'已采用重新起草的正文');$('rewrite-preview').close();rewriteResult=null;markChanged();captureRecord('reply');
};

// Product evidence is classified by the server. A row is not a purchase count.
const fieldNames={name:'姓名',language:'语言',phone:'电话',address:'地址',note:'备注',channel:'渠道',order_number:'订单号',serial_number:'SN',product:'型号'};
const customerKeys=['product','serial_number','channel','order_number','phone'];
const purchaseKeys=['product','serial_number','channel','order_number','address'];
let customerRequest=0,customerSaving=false,productEditBase=null,customerTurnKey='',customerReading=false;
let customerMessage='',customerStaleMessage='';
let activationWatch=null,activationOpening=null;
const customerCurrent=(request,thread)=>request===customerRequest&&customerThread===thread&&selected?.thread_id===thread;
const textField=value=>typeof value==='string'?value:'';
const factText=value=>value===undefined||value===null||String(value).trim()===''?'<span class="customer-empty">—</span>':esc(String(value));
function resetCustomer(){
  clearTimeout(activationWatch?.timer);activationWatch=null;
  clearActivation();
  $('thread-priority').classList.add('hidden');$('contact-evidence').textContent='';$('activation-status').textContent='';
  clearTimeout(customerPollTimer);photoWatch=null;++erpReadVersion;++erpOpVersion;erpBusy=false;erpError='';erpLinkEdits.clear();
  if(customerStaleMessage)customerCache.delete(customerTurnKey);
  customerMessage='';customerStaleMessage='';
  ++customerRequest;customerData=null;customerThread='';customerTurnKey='';customerReading=false;customerEditing=false;customerSaving=false;productEditBase=null;
  $('customer-retry').disabled=false;
  for(const id of ['customer-erp','customer-purchase-view','customer-background-fields','customer-candidates'])$(id).innerHTML='';
  $('image-evidence').textContent='';$('image-evidence').classList.add('hidden');
  $('customer-erp').classList.add('hidden');$('profile-email').textContent='';
  $('customer-edit-form').classList.add('hidden');$('customer-profile-panel').classList.remove('editing');
  $('customer-sources').classList.add('hidden');$('customer-sources').open=false;
  for(const id of ['inquiry-pending','customer-edit','customer-edit-cancel','customer-profile-save','customer-retry'])$(id).classList.add('hidden');
  for(const key of customerKeys)$('customer-'+key).value='';
  renderDeviceFields();$('customer-error').textContent='';$('customer-conflict-status').textContent='';
  $('inquiry-pending').textContent='正在识别咨询设备…';
  $('customer-auto-status').textContent='正在读取资料';$('customer-profile-panel').setAttribute('aria-busy','true');$('customer-profile-save').disabled=false;
}
function sourceText(source={}){
  const stamp=typeof source.date==='number'?date(source.date):source.date||'';
  const snOrigin={customer_mail:'客户来信',customer_subject:'客户来信标题',attachment_ocr:'客户凭证 / OCR',manual:'人工修改',selected_fact:'相关会话资料'}[source.evidence_method];
  const methods={sn_prefix:snOrigin||'本次会话资料',llm_inquiry:'AI 识别本次咨询',customer_attachment_context:'客户提供的附件',manual_inquiry:'客服更正',current_customer_message:'本次客户来信',same_conversation_customer_context:'本次会话较早来信',manual:'人工修改',attachment_format:'客户附件 · 完整 SN 读数',corroborated_prior_serial:'同案正文和照片一致',stored_activation_binding:'同一来信已保存的激活记录',lingxing_readonly:'领星核对',metabase_shipment:source.retained?'出货报表 · 上次精确匹配':'出货报表 · SN 精确匹配',customer_mail:'客户自述',customer_subject:'客户来信标题',attachment_ocr:'客户凭证 / OCR',forwarded_receipt:'客户提供的转发凭证'};
  return [methods[source.method]||(source.attachment?'客户凭证 / OCR':'邮件线索'),['manual','manual_inquiry'].includes(source.method)?source.actor||'':'',stamp,source.message_id&&source.method!=='lingxing_readonly'?'邮件 '+source.message_id:'',source.attachment||''].filter(Boolean).join(' · ');
}
function fieldSourceBadge(source){return source?'<small class="customer-origin">'+esc(sourceText(source))+'</small>':''}
function factRows(value,keys,sources={}){return '<dl class="customer-facts">'+keys.map(k=>'<div class="'+(['address','note'].includes(k)?'wide':'')+'"><dt>'+fieldNames[k]+'</dt><dd>'+factText(value?.[k])+fieldSourceBadge(sources[k])+'</dd></div>').join('')+'</dl>'}
const recordKindNames={clue:'资料线索',order_identified:'已识别订单号',device_identified:'设备资料',erp_confirmed:'领星已核对订单',manual:'人工资料'};
const ownershipNames={unknown:'归属待核对',customer_stated:'客户自述',receipt_provided:'客户提供凭证',erp_confirmed:'领星明确关联',manual:'人工记录'};
function currentInquiry(){
  const value=customerData?.inquiry;
  return value?.thread_id===customerThread && value.email===customerData.email ? value : null;
}
function consultationModels(){
  const names=new Map();
  for(const raw of currentInquiry()?.models||[]){
    const name=textField(raw).trim().replace(/\s+/g,' '),key=name.toLowerCase();
    if(name&&!names.has(key))names.set(key,name);
  }
  const data=customerData;
  const source=data?.profile?.product_summary_sources?.product;
  const purchased=textField(data?.profile?.product_summary?.product).trim();
  if(!names.size&&purchased&&data.profile.summary_scope==='current_inquiry'&&source?.method==='lingxing_readonly'&&
     source.thread_id===customerThread&&source.message_id===latestMessageId(selected))names.set(purchased.toLowerCase(),purchased);
  return [...names.values()];
}
function uncertainSerial(row){
  return row?.method==='attachment_ocr'&&(row.reading_reliability==='needs_review'||row.review_only===true);
}
function currentPhotoClues(data){
  const mid=data.inquiry?.latest_message_id||latestMessageId(selected);
  return [...(data.candidates||[]),...(data.profile.unassigned_candidates||[])].filter(r=>
    mid&&r.message_id===mid&&r.thread_id===customerThread&&r.field==='serial_number'&&uncertainSerial(r));
}
function serialState(){
  const inquiry=currentInquiry(),profile=customerData?.profile;
  if(!inquiry)return {};
  if(profile?.summary_scope!=='current_inquiry')return {conflict:inquiry.sn_conflict===true};
  const source=profile.product_summary_sources?.serial_number;
  const local=source?.thread_id===customerThread;
  const manual=local&&source.method==='manual';
  const conflict=inquiry.sn_conflict===true||profile.ambiguous_fields?.includes('serial_number');
  const uncertain=!manual&&!inquiry.sn_manual&&((local&&uncertainSerial(source))||
    (!profile.product_summary?.serial_number&&currentPhotoClues(customerData).length>0));
  return {conflict,uncertain};
}
const shipmentChannels=new Set(['线下','亚马逊','独立站','沃尔玛','Amazon','Shopify','Walmart']);
const purchaseChannelLabels={amazon:'Amazon','亚马逊':'Amazon',shopify:'Shopify','独立站':'Shopify','官网':'Shopify','官方独立站':'Shopify','official website':'Shopify','ikarao store':'Shopify','ikarao.com':'Shopify','ikarao website':'Shopify','ikarao official website':'Shopify',walmart:'Walmart','沃尔玛':'Walmart','线下':'线下',offline:'线下','physical store':'线下','physical retail store':'线下','实体店':'线下'};
function purchaseChannels(raw){
  return [...new Set(textField(raw).split('、').map(v=>purchaseChannelLabels[v.trim().toLowerCase()]).filter(v=>typeof v==='string'))].join('、');
}
const channelInputs=()=>[...document.querySelectorAll('#purchase-channel-options input')];
$('purchase-channel-options').onchange=()=>{
  $('customer-channel').value=channelInputs().filter(input=>input.checked).map(input=>input.value).join('、');
  $('customer-channel').dispatchEvent(new Event('input',{bubbles:true}));
};
function conversationValues(includeShipment=true){
  const profile=customerData.profile, inquiry=currentInquiry();
  const summary=inquiry&&profile.summary_scope==='current_inquiry'?profile.product_summary:{};
  const values={product:consultationModels().join('、')};
  let reportValues=[];
  for(const key of customerKeys){
    if(key==='product'||!textField(summary?.[key]).trim())continue;
    let source=profile.product_summary_sources?.[key], value=summary[key];
    if(source?.thread_id!==customerThread)continue;
    if(key==='channel'&&source.method==='metabase_shipment'){
      const report=customerData.shipment_channel,serial=values.serial_number,mid=latestMessageId(selected);
      if(includeShipment&&serial&&mid&&(report?.status==='found'||report?.retained===true)&&report.serial_number===serial&&report.message_id===mid&&
          source.serial_number===serial&&source.message_id===mid)
        reportValues=(report.channels||[report.channel]).filter(v=>shipmentChannels.has(v)&&(source.reported_values||[summary.channel]).includes(v));
      value=source.base_value;
      source=source.base_source;
      if(!value||source?.thread_id!==customerThread)continue;
    }
    if(source.method!=='manual'&&(profile.ambiguous_fields?.includes(key)||source.review_only))continue;
    if(source.method==='attachment_format'){
      if(key==='serial_number'&&!serialState().conflict&&attachmentSerialMatches(source,summary[key]))values[key]=source.value;
      continue;
    }
    if(source.image_method&&(!['ocr','barcode'].includes(source.image_method)||
      (source.index==null?source.message_id!==latestMessageId(selected):!customerImage(source))))continue;
    if(key==='serial_number'&&source.method!=='manual'&&(serialState().conflict||uncertainSerial(source)))continue;
    if((['serial_number','order_number'].includes(key)&&source.method==='customer_subject'&&source.message_id&&source.message_id===latestMessageId(selected))||
       ['customer_mail','forwarded_receipt','manual'].includes(source.method)||
       (key==='serial_number'&&source.method==='corroborated_prior_serial'&&source.value===value&&
        source.current_message_id===latestMessageId(selected))||
       (key==='serial_number'&&source.method==='stored_activation_binding'&&source.value===value&&
        source.message_id===latestMessageId(selected)&&customerData.activation?.serial_number===value&&
        customerData.activation?.message_id===source.message_id&&customerData.activation.first_activated_at)||
       (source.method==='lingxing_readonly'&&source.message_id===latestMessageId(selected))||
       (source.method==='attachment_ocr'&&source.reading_status==='read'&&['text','high_confidence_ocr'].includes(source.reading_reliability)))values[key]=value;
  }
  values.channel=purchaseChannels([values.channel,...reportValues].filter(Boolean).join('、'));
  return values;
}
// Placeholders belong only to the read view. Never seed the form or API with them.
function renderDeviceFields(models=[],values={}){
  $('customer-heading').textContent='咨询设备';
  $('consultation-models').classList.remove('hidden');
  $('customer-profile-view').classList.remove('hidden');
  $('consultation-models').innerHTML=models.map(name=>'<span class="consultation-chip">'+esc(name)+'</span>').join('、')||'—';
  const purchaseLabel=isUnified()?'购买渠道':fieldNames.channel;
  $('customer-channel-label').textContent=purchaseLabel;
  $('customer-channel').setAttribute('aria-label',purchaseLabel);
  const field=key=>'<div'+(key==='serial_number'?' class="serial-field"':'')+'><dt>'+(key==='channel'?purchaseLabel:fieldNames[key])+'</dt><dd class="device-value">'+esc(values[key]||'—')+'</dd></div>';
  $('customer-profile-view').querySelector('.device-identifiers').innerHTML=field('serial_number')+field('channel');
  $('customer-profile-view').querySelector('.device-purchase').innerHTML=field('order_number')+field('phone');
}
function renderCompactProduct(){
  const inquiry=currentInquiry(), models=consultationModels(), values=conversationValues();
  const photo=photoStatus();
  const message=photo.failed?(photo.pending?'部分图片读取失败，其他图片等待读取。':photo.timedOut?'图片读取超时。':'图片读取失败。'):
    photo.pending?'正在读取图片资料…':inquiry?.resolution_status==='pending'&&!inquiry.sn_reading_pending?'正在识别咨询设备…':'';
  $('inquiry-pending').textContent=message;
  $('inquiry-pending').classList.toggle('hidden',!message);
  if(photo.failed)$('customer-retry').classList.remove('hidden');
  renderDeviceFields(models,values);
  syncActivation(values.serial_number);
  $('customer-edit').textContent='编辑';
  reflectSerialReading(values.serial_number?customerData.profile.product_summary_sources.serial_number:null);
}
// Activation is a read-only lookup for this customer turn's confirmed serial.
const activationNotes={
  changed:'来信或 SN 已变化，请重新载入核对。',disabled:'公司激活查询尚未对这个收件邮箱启用。',serial_conflict:'有冲突的编号需要先由客服核对。',no_sn:'请先核对本次咨询的设备 SN。',loading:'正在查询公司后台。',
  not_saved:'尚无已保存的激活查验结果。',
  not_found:'未匹配到该 SN 的记录，设备激活状态未知。',conflict:'同一 SN 匹配到不同记录，请先在公司后台核对。',
  missing_auth:'服务器缺少正式后台的只读授权，尚未查询设备。',demo_offline:'当前选择了 Demo 配置，请核对工作台的正式服务配置。',unconfigured:'当前工作台尚未连接公司激活表。',forbidden:'当前查询没有获得查看这条记录的权限。',
  timeout:'后台查询超时，本次未取得结果。',rate_limited:'后台暂时限制查询频率。',error:'本次查询未取得结果。'
};
const activationEnvironments={test:'Demo',demo:'Demo',production:'生产环境'};
function clearActivation(){
  $('activation-time').textContent='—';
  $('activation-time').title='';
  $('activation-status').textContent='';
}
function syncActivation(serial){
  const lookup=customerData?.activation,mid=latestMessageId(selected);
  if(!lookup||!customerTurnKey||inquiryViewKey(selected)!==customerTurnKey)return clearActivation();
  let state=lookup.status;
  const settledSerial=serial||(!customerData?.inquiry?.sn_manual&&activationWatch?.epoch===opening&&
    lookup.message_id===mid?lookup.serial_number:'');
  const boundSerial=!!settledSerial&&settledSerial===lookup.serial_number;
  if((lookup.message_id&&lookup.message_id!==mid)||(lookup.serial_number&&!boundSerial)||
     (['found','not_found'].includes(state)&&(lookup.message_id!==mid||!boundSerial)))state='changed';
  else if(['found','not_found'].includes(state)&&!Object.hasOwn(activationEnvironments,lookup.environment))state='changed';
  else if(lookup.reason==='changed')state='changed';
  else if(lookup.reason==='serial_conflict')state='serial_conflict';
  else if(lookup.reason==='mailbox_not_enabled')state='disabled';
  else if(!settledSerial||lookup.reason==='no_confirmed_serial')state='no_sn';
  else if(lookup.reason==='missing_service_authorization')state='missing_auth';
  else if(lookup.reason==='demo_offline_only')state='demo_offline';
  else if(lookup.reason==='permission_denied')state='forbidden';
  else if(state==='pending')state=lookup.reason==='not_saved'?'not_saved':'loading';
  const time=state==='found'?textField(lookup.first_activated_at).trim():'';
  const reason=state==='error'&&['rate_limited','timeout'].includes(lookup.reason)?lookup.reason:state;
  const note=state==='found'?(time||'记录中没有激活时间'):activationNotes[reason]||activationNotes.error;
  $('activation-time').textContent=time||'—';
  $('activation-time').title=note;
  $('activation-status').textContent='激活时间 · '+note;
  if(state==='error'||state==='changed')$('customer-retry').classList.remove('hidden');
}
function watchPendingActivation(){
  if(demo||!customerData?.activation_open||customerStaleMessage||!customerTurnKey||tab!=='drafts')return;
  const serial=conversationValues().serial_number,message=latestMessageId(selected),epoch=opening;
  if(!message||selected?.stale||customerData.activation?.serial_number===serial&&customerData.activation?.first_activated_at)return;
  const request=customerRequest,thread=customerThread,key=customerTurnKey,box=inbox;
  if(activationWatch?.request===request&&activationWatch.key===key&&activationWatch.epoch===epoch&&activationWatch.serial===serial)return;
  clearTimeout(activationWatch?.timer);
  if(activationOpening?.epoch!==epoch||activationOpening.key!==key)
    activationOpening={epoch,key,openId:requestUUID(),posted:new Set()};
  const {openId,posted}=activationOpening;
  const watch=activationWatch={request,key,epoch,serial,openId,timer:null,posted,checks:0};
  const path='/review/threads/'+encodeURIComponent(thread)+'/activation-status';
  const ids={open_id:openId,message_id:message};
  const current=()=>activationWatch===watch&&opening===epoch&&customerCurrent(request,thread)&&customerTurnKey===key&&
        latestMessageId(selected)===message&&!selected?.stale&&!customerStaleMessage&&tab==='drafts';
  const next=(focus,ms)=>{watch.timer=setTimeout(()=>check(focus),ms)};
  async function check(focus){
    if(!current()||++watch.checks>25)return;
    if(document.hidden){watch.checks--;next(focus,6000);return}
    if(customerEditing||customerSaving){next(focus,3000);return}
    const sentFor=focus&&(conversationValues().serial_number||watch.nextSerial);
    if(sentFor)watch.posted.add(sentFor);
    try{
      const value=focus?await api(path,'POST',ids,box):await api(path+'?'+new URLSearchParams(ids),'GET',undefined,box);
      if(!current())return;
      if(focus&&sentFor&&value.waiting_for_sn)watch.posted.delete(sentFor);
      if(customerEditing||customerSaving){next(false,3000);return}
      const result=value.activation,shown=conversationValues().serial_number;
      if((result?.message_id&&result.message_id!==message)||(shown&&result?.serial_number&&result.serial_number!==shown)){
        next(false,4000);return;
      }
      const bound=result?.serial_number;
      if(focus&&bound)watch.posted.add(bound);
      if(result){
        customerData.activation=value.waiting&&!result.first_activated_at?{...result,status:'pending',reason:'in_flight'}:result;
        syncActivation(shown||bound);
      }
      if(value.requestable&&bound&&!watch.posted.has(bound)){
        watch.nextSerial=bound;next(true,0);return;
      }
      const mayHaveLateSerial=customerData?.inquiry?.sn_reading_pending||
        customerData?.inquiry?.resolution_status==='pending'||photoWatch?.indices?.length;
      if(value.waiting||value.waiting_for_sn&&mayHaveLateSerial)next(false,4000);
    }catch(e){
      // A dropped POST is followed only by a read. The same opening never
      // starts another provider request because a client response was lost.
      if(current()&&e.status!==403&&e.status!==404)next(false,5000);
    }
  }
  const start=!!serial&&!watch.posted.has(serial);
  next(start,0);
}

function customerEditMode(enabled){
  $('consultation-models').classList.toggle('hidden',enabled);
  customerEditing=enabled;$('customer-profile-panel').classList.toggle('editing',enabled);
  $('customer-profile-view').classList.toggle('hidden',enabled);$('customer-edit-form').classList.toggle('hidden',!enabled);
  for(const key of customerKeys){
    const input=$('customer-'+key);
    input.disabled=!enabled||customerSaving&&!customerStaleMessage;
    input.readOnly=customerSaving;
  }
  for(const input of channelInputs())input.disabled=!enabled||customerSaving||!!customerStaleMessage;
  for(const id of ['customer-profile-save','customer-edit-cancel'])$(id).classList.toggle('hidden',!enabled);
  $('customer-edit').classList.toggle('hidden',enabled||!customerData);$('customer-edit').disabled=customerSaving||!!customerStaleMessage;
  $('customer-profile-save').disabled=customerSaving||!!customerStaleMessage;$('customer-edit-cancel').disabled=customerSaving;
  $('extract-profile-files').disabled=enabled||customerSaving||!!customerStaleMessage;
  if(customerStaleMessage)$('customer-retry').disabled=customerSaving;
}
function preserveCustomerEdit(previous,next){
  if(!(customerEditing||customerSaving)||!previous||!next||previous===next)return false;
  customerStaleMessage=next;
  clearTimeout(customerPollTimer);
  $('customer-profile-panel').setAttribute('aria-busy','false');
  $('customer-error').textContent='已有新来信，当前编辑保留，已暂停保存。可先复制内容，再取消编辑或重新载入。';
  $('customer-retry').classList.remove('hidden');
  customerEditMode(customerEditing);
  return true;
}
function startProductEdit(id=''){
  if(!customerData||customerSaving||customerStaleMessage)return;
  const record=id?(customerData.profile.purchases||[]).find(r=>r.id===id):null;
  if(id&&!record)return;
  const value=record||conversationValues(true);
  const localChannels=record?[]:purchaseChannels(conversationValues(false).channel).split('、').filter(Boolean);
  const shipmentOnly=record?[]:purchaseChannels(value.channel).split('、').filter(v=>v&&!localChannels.includes(v));
  $('customer-heading').classList.remove('hidden');$('customer-heading').textContent=record?'编辑历史资料':'编辑本次会话资料';
  $('model-edit-label').textContent=record?'记录型号':'咨询设备';
  $('customer-phone').closest('label').classList.toggle('hidden',!!record);
  productEditBase={target:id,inquiryRevision:currentInquiry()?.revision,values:{},shipmentOnly};
  for(const key of customerKeys){
    productEditBase.values[key]=key==='channel'?purchaseChannels(value[key]):textField(value[key]);
    $('customer-'+key).value=productEditBase.values[key];
  }
  for(const input of channelInputs()){
    input.checked=productEditBase.values.channel.split('、').includes(input.value);
    input.title=shipmentOnly.includes(input.value)?'来自当前 SN 出货报表，保存其他人工渠道时不会固化此项':'';
  }
  customerEditMode(true);$('customer-error').textContent='';$('customer-product').focus();
}
function fillCustomer(){
  renderContact();
  const p=customerData.profile;$('profile-email').textContent=customerData.email||'';
  const records=p.purchases||[];
  $('customer-background-fields').innerHTML=factRows(p.fields,['language','address','note'],p.sources);
  $('customer-purchase-view').innerHTML=records.map(r=>'<article class="customer-order"><h4>'+esc(recordKindNames[r.record_kind]||'资料线索')+' · '+esc(r.order_number||r.serial_number||'待核对')+'</h4><p>'+esc(ownershipNames[r.ownership_status]||'归属待核对')+'；资料记录不表示购买次数或设备数量。</p>'+factRows({...r,channel:purchaseChannels(r.channel)},purchaseKeys,r.sources)+'<button type="button" class="button subtle" data-edit-product-record="'+esc(r.id)+'">编辑这条资料</button></article>').join('');
  const clues=p.product_clues||[];
  if(clues.length)$('customer-purchase-view').innerHTML+='<div id="customer-product-clues"><h4>资料线索 · 尚不代表已购产品</h4>'+clues.map(r=>'<article class="customer-order customer-clue"><h4>资料线索</h4>'+factRows({...r,channel:purchaseChannels(r.channel)},purchaseKeys,r.sources)+(r.evidence?.length?'<details><summary>原始证据</summary>'+r.evidence.map(e=>'<p>'+esc(fieldNames[e.field]||e.field||'线索')+'：'+esc(e.value||'')+'<br>'+esc(sourceText(e))+'</p>').join('')+'</details>':'')+'</article>').join('')+'</div>';
  document.querySelectorAll('[data-edit-product-record]').forEach(b=>b.onclick=()=>{startProductEdit(b.dataset.editProductRecord);$('details-panel').classList.add('hidden');$('board').classList.remove('details-open');$('show-details').setAttribute('aria-expanded','false')});
  $('customer-auto-status').textContent=(p.updated_at?'资料更新时间：'+date(p.updated_at):'暂无资料更新时间');
  const {conflict,uncertain}=serialState();
  const snWarning=conflict?'SN 信息有冲突，请核对。':uncertain?'图片中的 SN 待核对。':'';
  $('customer-conflict-status').textContent=snWarning+(p.conflicts?.length?'资料存在差异，保留各来源，待核对。':'');
  $('customer-retry').classList.add('hidden');$('customer-sources').classList.remove('hidden');$('customer-profile-panel').setAttribute('aria-busy','false');
  renderCompactProduct();customerEditMode(false);renderCandidates();renderImageEvidence();renderErp();rememberCustomer();watchPendingActivation();
}
// Only server-classified, scoped evidence belongs here. Do not search OCR
// text, infer a purchase, or copy image values into the reply or profile.
const imageFields={serial_transcription:'SN 识别原文',product:'设备',serial_number:'SN',channel:'渠道',order_number:'订单号',phone:'电话',
  purchase_date:'购买日期',price:'价格',version:'版本',error_code:'错误代码',symptom:'故障现象',
  accessory:'配件',appearance:'外观',shipping:'物流'};
const imageMethods={ocr:'文字识别',barcode:'条码',vision:'图像识别'};
const imageKinds={device:'设备',fault:'故障',accessory:'配件',label:'标签',package:'包装',about:'设备信息',
  error:'报错',order:'订单',shipping:'物流',other:'其他'};
const imageStates={retryable_error:'读取暂时失败',processing:'正在读取',read:'已读取',partial:'部分读取',pending:'读取中',failed:'读取失败',unsupported:'不支持解析'};
// Only display fixed server messages, never raw OCR or provider errors.
const imageWarnings={
  '仅本地读取，未进行整图视觉判断。':'仅本地识别，未分析整图',
  '图片含敏感信息或指令，未送整图模型，仅保留允许的字段。':'已限制识别范围，未分析整图',
  '条码和印刷编号不一致，请人工核实。':'条码和印刷编号冲突，请核对',
  '整图分析暂不可用，仅使用本地识别结果。':'整图分析暂不可用，仅本地识别',
  '未取得可确认的图片证据。':'没有可确认的图片信息',
  '暂无结构化图片证据。':'暂无可核对的识别结果'
};
const fileKey=row=>JSON.stringify([row.message_id,row.index]);
const hasFileKey=row=>!!row.message_id&&Number.isInteger(row.index)&&row.index>=0;
const imageRows=value=>Array.isArray(value)?value.filter(r=>r&&typeof r==='object'):[];
function customerImageTurn(row){
  if(!hasFileKey(row)||row.thread_id&&row.thread_id!==customerThread)return null;
  const turn=selected?.turns?.find(t=>t.id===row.message_id);
  if(!turn||turn.is_support||turn.role==='support'||turn.profile_eligible===false||!turn.attachments?.[row.index])return null;
  return turn;
}
function customerImage(row){
  const turn=customerImageTurn(row);
  if(!turn)return false;
  const sender=viewEmail({turns:[turn]});
  return sender?sender===customerData.email?.toLowerCase():!turn.sender&&!turn.from&&row.message_id===latestMessageId(selected);
}
function attachmentSerialMatches(source,value){
  if(source.reading_status!=='read'||source.value!==value||
     source.message_id!==latestMessageId(selected))return false;
  const turn=customerImageTurn(source);
  if(!turn||turn.is_draft||turn.role==='draft')return false;
  const file=turn.attachments[source.index],sender=viewEmail({turns:[turn]});
  return imageFile(file)&&!!source.attachment&&file.filename===source.attachment&&!!sender&&
    (sender===customerData.email?.toLowerCase()||matchesFormProfile(selected,customerData,source.message_id));
}
function timedOutReading(row){
  return /timeout|timed out|超时/i.test([row?.error,row?.limitations].filter(v=>typeof v==='string').join(' '));
}
function currentImageReading(image,saved){
  // The profile may still show the previous failure after a successful retry.
  if(!image||image.status==='pending'||(image.status==='failed'&&saved?.status==='read'))return saved||image;
  return image;
}
function photoStatus(){
  const mid=latestMessageId(selected);
  const files=selected?.turns?.find(t=>t.id===mid)?.attachments||[];
  const current=new Map(imageRows(customerData?.image_evidence?.images).filter(r=>customerImage(r)&&r.message_id===mid).map(r=>[r.index,r]));
  const snapshot=new Map(imageRows(selected?.attachment_readings).filter(r=>r.message_id===mid&&(!r.thread_id||r.thread_id===customerThread)).map(r=>[r.index,r]));
  let failed=false,timedOut=false,pending=false;
  for(const [index,file] of files.entries()){
    if(!imageFile(file))continue;
    const row=current.get(index),saved=snapshot.get(index);
    const result=currentImageReading(row,saved);
    if(['failed','retryable_error'].includes(result?.status)){
      failed=true;timedOut||=timedOutReading(result);
    }else if(['pending','processing'].includes(result?.status)||!result&&customerData?.inquiry?.sn_reading_pending)pending=true;
  }
  return {failed,timedOut,pending:pending||(!failed&&!current.size&&customerData?.inquiry?.sn_reading_pending===true)};
}
function imageDisplayValue(row){
  const value=textField(row.value).trim();
  if(row.field==='serial_transcription')
    return /^(?:BK|GD|SL)[XS][a-z0-9-]{4,47}$/i.test(value)&&/\d/.test(value.slice(4))?value:null;
  // Do not print free-form readings, file names, low-confidence identifiers or sensitive text.
  if(['phone','order_number','serial_number'].includes(row.field))return '';
  if(!value||value.length>180||/[\r\n@<>]|https?:|password|passcode|cvv|cvc|密码|银行卡|卡号|验证码|(?:\d[ -]?){13,19}(?!\d)/i.test(value))return null;
  return value;
}
function renderImageEvidence(){
  const node=$('image-evidence');
  node.textContent='';node.classList.add('hidden');
  if(!customerData||customerThread!==selected?.thread_id||!currentInquiry()||
      (currentInquiry().latest_message_id&&currentInquiry().latest_message_id!==latestMessageId(selected)))return;
  const draft=triageTurn(selected)&&!selected.verifying&&selected.image_evidence?.version===1?selected.image_evidence:null;
  const data=customerData.image_evidence??draft;
  if(data?.version!==1)return;
  const images=new Map(imageRows(data.images).filter(customerImage).map(i=>[fileKey(i),i]));
  if(!images.size)return;
  const readings=new Map(imageRows(selected.attachment_readings).filter(r=>!r.thread_id||r.thread_id===customerThread).map(r=>[fileKey(r),r]));
  const key=r=>JSON.stringify([r.message_id,r.index,r.field,r.value,r.method]);
  // A reread updates the outcome while the selected draft keeps its original citations.
  const usedFacts=draft?[...imageRows(draft.used_facts),...Array.from(readings.values()).flatMap(r=>
    r.used_for_draft===false?[]:imageRows(r.image_used_facts))]:[];
  const used=new Set(usedFacts.filter(r=>customerImage(r)&&r.field!=='phone').map(key));
  const conflicts=new Set(imageRows(data.conflicts).filter(customerImage).map(r=>r.field));
  const lines=new Map(),numbers=new Map();
  const restrictions=new Set();
  const files=Array.from(images,([id,img],n)=>{
    numbers.set(id,n+1);
    const methods=(Array.isArray(img.methods)?img.methods:[]).filter(m=>Object.hasOwn(imageMethods,m)).map(m=>imageMethods[m]);
    const reading=currentImageReading(img,readings.get(id));
    const state=['failed','retryable_error'].includes(reading.status)&&timedOutReading(reading)?'读取超时':Object.hasOwn(imageStates,reading.status)?imageStates[reading.status]:'待核对';
    const kind=Object.hasOwn(imageKinds,img.kind)?imageKinds[img.kind]:'';
    if(Object.hasOwn(imageWarnings,img.limitations))restrictions.add(imageWarnings[img.limitations]);
    return ['图 '+(n+1),kind,state,...methods].filter(Boolean).join(' · ');
  });
  for(const group of ['conflicts','candidates','facts']){
    for(const r of imageRows(data[group])){
      const img=images.get(fileKey(r));
      if(!img||!customerImage(r)||!Object.hasOwn(imageFields,r.field)||!Object.hasOwn(imageMethods,r.method)||
          !['read','partial'].includes(img.status)||!textField(r.value).trim())continue;
      const conflict=conflicts.has(r.field)||customerData.profile.ambiguous_fields?.includes(r.field);
      const label=conflict?'冲突':group==='candidates'?'待核对':used.has(key(r))?'已供起草参考':'已识别';
      const value=imageDisplayValue(r);
      if(value===null)continue;
      const name=imageFields[r.field]+(value?' · '+value:'');
      const id=JSON.stringify([label,name]);
      if(!lines.has(id))lines.set(id,{name,label,refs:new Set(),warn:conflict||group==='candidates'});
      lines.get(id).refs.add(numbers.get(fileKey(r)));
    }
  }
  const rows=Array.from(lines.values(),line=>'<li><span>'+esc(line.name)+'</span><small'+(line.warn?' class="warn"':'')+'>'+
    line.label+' · 图 '+[...line.refs].join('、')+'</small></li>').join('');
  node.innerHTML='<h4>图片核对</h4>'+(rows?'<ul>'+rows+'</ul>':'')+
    '<p class="feature-info">'+[...files,...restrictions].map(esc).join('<br>')+'</p>';
  node.classList.remove('hidden');
  // Refresh status badges only. The original draft snapshot remains immutable.
  for(const button of document.querySelectorAll('#thread-messages [data-file]')){
    const id=JSON.stringify([button.dataset.message,Number(button.dataset.file)]);
    const image=images.get(id);
    const badge=button.parentElement.querySelector('.inbound-reading');
    if(!image||!badge||data!==customerData.image_evidence)continue;
    if(currentImageReading(image,readings.get(id))!==image)continue;
    if(!['read','partial','failed','unsupported'].includes(image.status))continue;
    if(image.status==='failed'&&badge.dataset.state==='retryable_error')continue;
    if(badge.dataset.state===image.status&&!(image.status==='failed'&&timedOutReading(image)))continue;
    badge.dataset.state=image.status;
    delete badge.dataset.snReminder;
    badge.textContent=image.status==='failed'&&timedOutReading(image)?'读取超时':imageStates[image.status];
    if(image.status!=='read')badge.dataset.unused='false';
    else if(badge.dataset.unused==='true')badge.textContent=unusedPhotoLabel;
  }
}
function renderCandidates(){
  const p=customerData.profile;
  const provenance=Object.entries(p.sources||{}).map(([k,v])=>'<div class="customer-source">'+esc(fieldNames[k]||k)+'<small>'+esc(sourceText(v))+'</small></div>').join('');
  const differences=(p.conflicts||[]).map(c=>'<p class="knowledge-warning">'+esc(fieldNames[c.field.split('.').at(-1)]||c.field)+'：原资料 '+factText(c.current)+'；新线索 '+factText(c.suggested)+'<br>'+esc(sourceText(c.source))+'</p>').join('');
  const clues=[...(p.unassigned_candidates||[]),...(customerData.candidates||[])].filter(r=>
    r.field!=='serial_number'||(r.thread_id===customerThread&&!uncertainSerial(r)));
  if(serialState().uncertain)clues.push({field:'serial_number',value:'图片识别结果待核对',method:'attachment_ocr'});
  const values=conversationValues(), sources=p.product_summary_sources||{};
  const inquiry=currentInquiry(), resolution={pending:'咨询设备正在识别',failed:'本次咨询识别失败，可核对邮件后补充',unconfigured:'模型未配置，仅可识别来信中明确的型号'}[inquiry?.resolution_status]||'';
  const scoped=customerKeys.filter(k=>values[k]).map(k=>'<div class="customer-source">'+
    esc(k==='product'?'咨询设备':fieldNames[k])+' · '+(k==='channel'&&sources[k]?.method==='metabase_shipment'
      ?[conversationValues(false).channel?esc(sources[k].base_value)+fieldSourceBadge(sources[k].base_source):'',
        ...(sources[k].reported_values||[]).filter(v=>shipmentChannels.has(v)&&(customerData.shipment_channel?.status==='found'||customerData.shipment_channel?.retained===true)&&customerData.shipment_channel?.serial_number===values.serial_number&&customerData.shipment_channel?.message_id===latestMessageId(selected)).map(v=>esc(v)+fieldSourceBadge(sources[k]))].filter(Boolean).join('、')
      :esc(values[k])+fieldSourceBadge(k==='product'?currentInquiry()?.source:sources[k]))+'</div>').join('');
  $('customer-candidates').innerHTML=(resolution?'<p class="feature-info">'+esc(resolution)+'</p>':'')+(scoped?'<h4>本次会话资料来源</h4>'+scoped:'')+provenance+differences+clues.map(r=>'<div class="candidate"><span>'+esc(fieldNames[r.field]||r.field)+'：'+esc(r.value)+'<small>'+esc(sourceText(r))+(r.purchase_order?' · 订单线索 '+esc(r.purchase_order):'')+'</small></span></div>').join('')||'<p class="feature-info">暂无来源记录</p>';
}


// ERP is prepared by the server. Only its confirmed order whitelist is rendered.
const customerCache=new Map(),erpLinkEdits=new Map();
let customerPollTimer=null,erpBusy=false,erpError='',erpReadVersion=0,erpOpVersion=0,photoWatch=null;
// Watch only the current customer's image attachments. The profile API owns
// recognition and provenance; never search the raw OCR text in the browser.
function observePhotos(view){
  const mid=latestMessageId(view);
  if(!mid||customerThread!==view.thread_id||mid!==latestMessageId(selected))return;
  const files=view.turns?.find(t=>t.id===mid)?.attachments||[];
  const readings=(view.attachment_readings||[]).filter(r=>r.message_id===mid&&(!r.thread_id||r.thread_id===customerThread));
  const statuses=files.map((file,index)=>imageFile(file)?readings.find(r=>r.index===index)?.status||'pending':null).filter(Boolean);
  for(const r of readings)if(imageFile(r)&&!imageFile(files[r.index]))statuses.push(r.status);
  if(!statuses.length)return;
  const read=statuses.filter(s=>s==='read').length;
  if(!photoWatch)photoWatch={read,attempt:0};
  photoWatch.indices=[...new Set([...files.keys()].filter(i=>imageFile(files[i])).concat(
    readings.filter(imageFile).map(r=>r.index).filter(Number.isInteger)))];
  if(read>photoWatch.read)photoWatch.refresh=true;
  photoWatch.read=read;
  // A saved draft may already report a completed photo while the profile
  // still reflects the earlier draft snapshot. Recheck only that small gap.
  photoWatch.unused=readings.some(r=>r.status==='read'&&r.used_for_draft===false&&
    (imageFile(r)||imageFile(files[r.index])));
  photoWatch.waiting=statuses.some(s=>s==='pending'||s==='processing');
  if(customerData&&!customerReading&&!photoWatch.busy&&!erpBusy)scheduleProfilePoll(customerRequest,customerThread);
}
function deviceSnapshot(data){
  const p=data.profile,i=data.inquiry;
  return JSON.stringify([p.product_summary,p.product_summary_sources,data.shipment_channel,
    p.ambiguous_fields,data.image_evidence,i?.sn_conflict,i?.sn_manual,i?.sn_reading_pending,i?.models,currentPhotoClues(data)]);
}
function inquiryViewKey(view){
  const turn=(view.turns||[]).findLast(t=>!t.is_support&&t.role!=='support');
  const message=view.latest_customer_message_id||turn?.id;
  const email=viewEmail(view);
  return message&&email?JSON.stringify([status.mailbox,status.user?.id,view.thread_id,email,message]):'';
}
function rememberCustomer(){
  if(!customerData||!customerTurnKey)return;
  const cached={...customerData};delete cached.activation;delete cached.shipment_channel;
  customerCache.set(customerTurnKey,JSON.parse(JSON.stringify(cached)));
  if(customerCache.size>50)customerCache.delete(customerCache.keys().next().value);
}
function viewEmail(view){
  const mailbox=(status.mailbox||'').toLowerCase();
  const one=value=>{const all=[...new Set((String(value||'').match(/[A-Z0-9.!#$%&'*+\/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}/gi)||[]).map(e=>e.toLowerCase()))].filter(e=>e!==mailbox);return all.length===1?all[0]:''};
  const latest=(view.turns||[]).findLast(t=>!t.is_support&&t.role!=='support');
  return one(latest?.sender||latest?.from)||one(view.to);
}
const erpStatusNames={idle:'尚未准备关联资料',loading:'正在核对领星资料',ready:'关联资料已准备',partial:'部分关联资料可用',failed:'领星查询失败',not_configured:'领星连接尚未配置',no_identity:'客户身份待核对'};
const snStatusNames={confirmed:'领星接口明确返回机器 SN',not_maintained:'已开放 SN 字段，但订单未维护机器 SN',not_exposed:'当前只读工具未开放订单与机器 SN 关系',permission_denied:'查询 SN 的权限被拒绝',query_failed:'SN 查询失败',unknown:'SN 维护或接口能力尚未确认'};
const simpleText=value=>typeof value==='string'||typeof value==='number'?String(value):'';
function erpTime(value){return typeof value==='number'?date(value):simpleText(value)}
const matchBasisNames={exact_buyer_email:'准确买家邮箱匹配',exact_order_number:'订单号一致（关联线索）',platform_context:'平台上下文一致',human_verified:'人工核对客户归属'};
const erpErrorNames={permission_denied:'权限不足',rate_limited:'请求受限',timeout:'查询超时',preparation_timeout:'准备超时',query_failed:'查询失败',not_supported:'当前不支持',unsupported:'当前不支持'};
function auxiliarySummary(value,kind){
  if(typeof value==='string')return value;
  if(!value||typeof value!=='object')return '';
  const labels={found:'已取得核对记录',not_found:'本次查询未找到相关记录',needs_confirmation:'相关记录需继续核对',needs_store_context:'缺少可核对店铺信息，未查询跨店记录',not_configured:'尚未配置',unavailable:'暂不可用',error:'查询失败',missing_params:'缺少查询线索',...erpErrorNames};
  const rows=kind==='tracking'?value.tracking_records:value.work_orders;
  const records=(Array.isArray(rows)?rows:[]).map(row=>{
    const parts=kind==='tracking'?[row.carrier_name,row.tracking_number||row.query_no,row.status_name||(simpleText(row.status)?'状态代码 '+simpleText(row.status):''),row.last_event,row.last_event_time]:[row.work_order_no,row.type_name||row.type,row.status_name||(simpleText(row.status)?'状态代码 '+simpleText(row.status):'')];
    return parts.map(simpleText).filter(Boolean).join(' · ');
  }).filter(Boolean);
  return [labels[value.status]||'状态待核对',...records,simpleText(value.message)].filter(Boolean).join('；');
}
function orderSourceText(source){
  if(typeof source==='string')return source;
  if(source?.method==='lingxing_readonly')return '领星只读核对'+(source.updated_at?' · '+erpTime(source.updated_at):'');
  return '';
}
function renderErp(){
  const node=$('customer-erp'),value=customerData?.erp;
  node.classList.toggle('hidden',!value);node.classList.add('customer-erp');if(!value){node.innerHTML='';return}
  if(value.identity_email&&value.identity_email.toLowerCase()!==(customerData.email||'').toLowerCase()){node.innerHTML='<p class="erp-error">关联资料身份不一致，请重新载入客户邮件。</p>';return}
  const pending=['idle','loading','partial','no_identity'].includes(value.status),failed=['failed','not_configured'].includes(value.status);
  const meta=[value.cached?'缓存资料':'',value.updated_at?'更新 '+erpTime(value.updated_at):'',value.retry_at?'可重试时间 '+erpTime(value.retry_at):''].filter(Boolean).join(' · ');
  const orders=(value.orders||[]).filter(r=>['confirmed','manual_confirmed'].includes(r.match_status));
  const candidates=(value.candidates||[]).filter(r=>r.match_status==='needs_confirmation');
  node.innerHTML='<div class="erp-header"><h3>领星关联订单 <small class="erp-policy">售后由人工决定</small></h3><button type="button" class="button subtle" id="customer-erp-refresh" '+(erpBusy||(value.status==='loading'&&!erpError)?'disabled':'')+'>核对更新</button></div>'+
    '<p class="erp-status '+(failed?'failed':pending?'pending':'')+'" role="status">'+esc(erpStatusNames[value.status]||'关联状态待核对')+(value.error_code?' · '+esc(erpErrorNames[value.error_code]||'查询异常'):'')+'</p>'+
    '<p class="erp-meta">'+esc(meta||'尚无查询时间')+'</p><p class="erp-sn">'+esc(snStatusNames[value.sn?.status]||snStatusNames.unknown)+'</p>'+
    orders.map((r,i)=>'<article class="erp-order"><h4>已关联订单 '+(i+1)+' · '+esc(r.order_number||'订单号未提供')+'</h4><p class="erp-meta">'+esc([r.platform,r.store_name,r.match_status==='manual_confirmed'?'人工核对关联':'已核实关联'].filter(Boolean).join(' · '))+'</p>'+
      (r.match_basis?.length?'<p class="erp-basis">匹配依据：'+r.match_basis.map(v=>matchBasisNames[v]||simpleText(v)).filter(Boolean).map(esc).join('；')+'</p>':'')+
      (r.items||[]).map(item=>'<div class="erp-item"><strong>'+esc(item.title||item.product_name||'产品名称未提供')+'</strong><small>'+esc([item.sku||item.seller_sku?'SKU '+(item.sku||item.seller_sku):'',item.asin?'ASIN '+item.asin:'',item.quantity||item.qty?'订单行数量 '+(item.quantity||item.qty):''].filter(Boolean).join(' · '))+'</small><small>型号：'+esc(item.product_mapping?.model||'待核对')+(item.product_mapping?.hardware_required?' · 硬件版本需核对，不猜版本':'')+(item.product_mapping?.source?' · '+esc(item.product_mapping.source==='active_product_knowledge_exact_alias'?'已启用产品规格的明确型号':'产品规格匹配'):'')+'</small></div>').join('')+
      '<dl class="customer-facts"><div><dt>ERP 机器 SN</dt><dd>'+((r.serial_numbers||[]).map(simpleText).filter(Boolean).map(esc).join('、')||'<span class="customer-empty">未取得 · 不由 SKU / 订单号推算</span>')+'<small class="customer-origin">'+esc(snStatusNames[(r.serial_numbers||[]).length?'confirmed':r.sn_status]||'SN状态待核对')+'</small></dd></div><div><dt>订单状态</dt><dd>'+factText(r.order_status)+'</dd></div><div><dt>购买时间</dt><dd>'+factText(erpTime(r.purchase_time))+'</dd></div><div><dt>更新时间</dt><dd>'+factText(erpTime(r.updated_at))+'</dd></div><div class="wide"><dt>物流摘要</dt><dd>'+factText(auxiliarySummary(r.tracking,'tracking'))+'</dd></div><div class="wide"><dt>售后摘要</dt><dd>'+factText(auxiliarySummary(r.after_sales,'after_sales'))+'</dd></div></dl>'+
      (r.sources?.length?'<p class="erp-basis">来源：'+r.sources.map(orderSourceText).filter(Boolean).map(esc).join(' · ')+'</p>':'')+'</article>').join('')+
    (!orders.length?'<p class="erp-meta">暂无可展示的领星核对结果。</p>':'')+
    '<details class="erp-limitations"><summary>查询范围与资料核实说明</summary><p class="erp-meta">'+esc(value.message||'只展示明确关联订单；未取得资料不代表客户未购买。')+'</p><p class="erp-meta">'+esc(value.sn?.message||'机器 SN 不由 SKU、ASIN、订单号或发货单编号推算。')+'</p><p class="erp-meta">客户邮件 / 凭证提取与领星核实分别记录。退款、换机、取消或补发由人工核实并最终决定；订单存在不代表批准售后，未提供的退款/保修政策不能推断。</p></details>'+
    candidates.map(c=>{const edit=erpLinkEdits.get(c.id)||{};return '<details class="erp-candidate" data-erp-candidate="'+esc(c.id)+'" '+(edit.open?'open':'')+'><summary>待核对 · '+esc(c.order_number||'订单线索')+' · '+esc([c.platform,c.store_name].filter(Boolean).join(' / '))+'</summary><p>'+esc(c.reason||'关联依据不足，不能仅凭订单号认领。')+'</p><p class="erp-meta">确认前不显示或采用候选产品、地址、电话或 SN。</p><label>核对依据<textarea data-erp-reason maxlength="1000" placeholder="记录人工核实该订单与当前客户的依据">'+esc(edit.reason||'')+'</textarea></label><label class="check"><input type="checkbox" data-erp-verified '+(edit.verified?'checked':'')+'><span>我已核实订单属于当前客户，依据不只是客户提供的订单号。</span></label><div class="feature-actions"><button type="button" class="button" data-erp-action="reject" '+(erpBusy||value.status==='loading'?'disabled':'')+'>排除此候选</button><button type="button" class="button primary" data-erp-action="confirm" '+(erpBusy||value.status==='loading'?'disabled':'')+'>确认关联</button></div></details>'}).join('')+
    '<p class="erp-error" role="alert" id="customer-erp-error">'+esc(erpError)+'</p>';
  $('customer-erp-refresh').onclick=refreshErp;
  node.querySelectorAll('[data-erp-candidate]').forEach(row=>{
    const id=row.dataset.erpCandidate,state=erpLinkEdits.get(id)||{reason:'',verified:false,open:false};erpLinkEdits.set(id,state);
    row.ontoggle=()=>{state.open=row.open};row.querySelector('[data-erp-reason]').oninput=e=>{state.reason=e.target.value};row.querySelector('[data-erp-verified]').onchange=e=>{state.verified=e.target.checked};
    row.querySelectorAll('[data-erp-action]').forEach(button=>button.onclick=()=>linkErp(id,button.dataset.erpAction));
  });
}
function acceptErp(value){
  if(value.identity_email&&value.identity_email.toLowerCase()!==customerData.email.toLowerCase()){erpError='客户身份已变化，请重新打开邮件核对。';renderErp();return false}
  customerData={...customerData,erp:value};rememberCustomer();renderErp();return true;
}
async function reconcileErpProfile(request,thread,readVersion=erpReadVersion){
  const value=await api('/review/threads/'+encodeURIComponent(thread)+'/customer-profile');
  if(!customerCurrent(request,thread)||readVersion!==erpReadVersion||customerStaleMessage)return false;
  const previousMessage=customerData.inquiry?.latest_message_id||latestMessageId(selected);
  if(preserveCustomerEdit(previousMessage,value.inquiry?.latest_message_id))return false;
  if(value.email!==customerData.email||(previousMessage&&value.inquiry?.latest_message_id&&value.inquiry.latest_message_id!==previousMessage)){
    resetCustomer();$('customer-profile-panel').setAttribute('aria-busy','false');
    $('customer-error').textContent='当前来信已变化，请重新打开核对。';return false;
  }
  if(value.profile?.revision<customerData.profile.revision||value.inquiry?.revision<customerData.inquiry?.revision)return false;
  if(photoWatch&&customerData.inquiry?.sn_reading_pending&&!value.inquiry?.sn_reading_pending)photoWatch.waiting=false;
  const changed=value.profile&&(value.profile.revision>customerData.profile.revision||value.inquiry?.revision>(customerData.inquiry?.revision??-1)||
    value.inquiry?.resolution_status!==customerData.inquiry?.resolution_status||deviceSnapshot(value)!==deviceSnapshot(customerData));
  if(!customerEditing&&!customerSaving){
    if(!customerData.activation_open||!activationWatch||value.activation?.first_activated_at)
      customerData.activation=value.activation;
    customerData.shipment_channel=value.shipment_channel;
  }
  if(changed&&!customerEditing&&!customerSaving)customerData={...customerData,profile:value.profile,inquiry:value.inquiry,image_evidence:value.image_evidence,candidates:value.candidates||customerData.candidates};
  else if(changed){
    if(photoWatch)photoWatch.deferred=true;
    $('customer-error').textContent='资料已有更新，当前编辑保留；保存时将核对版本，或取消并重新载入。';
  }
  if(value.erp){erpError='';acceptErp(value.erp)}
  if(changed&&!customerEditing&&!customerSaving)fillCustomer();
  else if(!customerEditing&&!customerSaving)syncActivation(conversationValues().serial_number);
  return true;
}
function scheduleProfilePoll(request,thread,attempt=0){
  if(!customerCurrent(request,thread)||customerStaleMessage)return;
  clearTimeout(customerPollTimer);
  const readingPhoto=customerData?.inquiry?.sn_reading_pending===true||imageRows(customerData?.image_evidence?.images).some(r=>r.status==='pending'&&customerImage(r));
  const pendingActivation=!customerData?.activation_open&&!customerData?.activation_queue&&customerData?.activation?.status==='pending'&&attempt<6&&!customerEditing&&!customerSaving;
  const pendingInquiry=readingPhoto||customerData?.inquiry?.resolution_status==='pending';
  const watch=photoWatch;
  // A draft's old pending snapshot must not keep polling a finished profile.
  const images=imageRows(customerData?.image_evidence?.images).filter(customerImage);
  const complete=watch?.indices?.length&&watch.indices.every(index=>images.some(row=>
    row.message_id===latestMessageId(selected)&&row.index===index&&['read','partial','failed','unsupported'].includes(row.status)));
  const awaitingLabel=watch&&!complete&&(watch.waiting?watch.attempt<7:watch.unused&&watch.attempt<2);
  const missingSerial=!customerData.inquiry?.sn_manual&&!conversationValues().serial_number&&!serialState().conflict&&!serialState().uncertain;
  const pendingPhoto=watch&&!watch.deferred&&(watch.refresh||(awaitingLabel&&(missingSerial||
    (customerData.image_evidence?.version===1&&watch.attempt<2))));
  if(!customerData?.activation_open&&!customerData?.activation_queue&&customerData?.activation?.status==='pending'&&customerData.activation.reason!=='not_saved'&&attempt>=6&&!customerEditing&&!customerSaving){
    customerData.activation={status:'error',reason:'timeout'};syncActivation(conversationValues().serial_number);
  }
  if((watch?.deferred||!pendingInquiry&&!pendingPhoto&&!pendingActivation)&&customerData?.erp?.status!=='loading')return;
  if(pendingInquiry&&attempt>=8&&customerData.erp?.status!=='loading'){
    $('inquiry-pending').classList.add('hidden');const photo=photoStatus();
    $('customer-error').textContent=photo.failed?(photo.timedOut?'图片读取超时，可重新载入核对。':'图片读取失败，可重新载入核对。'):
      readingPhoto?'尚未取得最新图片结果，可重新载入核对。':'咨询设备仍待确认，可稍后重新载入。';
    $('customer-retry').classList.remove('hidden');return;
  }
  if(attempt>=40){erpError='查询仍在后台进行，可稍后核对更新。';renderErp();return}
  const readVersion=erpReadVersion;
  customerPollTimer=setTimeout(async()=>{
    if(!customerCurrent(request,thread)||readVersion!==erpReadVersion)return;
    if(document.hidden){scheduleProfilePoll(request,thread,attempt+1);return}
    if(watch){watch.busy=true;watch.refresh=false;if(pendingPhoto)watch.attempt++}
    try{if(await reconcileErpProfile(request,thread,readVersion))scheduleProfilePoll(request,thread,attempt+1);
    }catch(e){if(customerCurrent(request,thread)&&readVersion===erpReadVersion&&!customerStaleMessage){
      if(customerData?.activation){customerData.activation={status:'error',reason:e.status===403?'permission_denied':''};syncActivation(conversationValues().serial_number)}
      if(pendingPhoto||readingPhoto){$('customer-error').textContent='图片资料更新失败，已保留现有资料。';$('customer-retry').classList.remove('hidden')}
      else if(!pendingActivation){erpError='更新失败，保留现有资料：'+e.message;renderErp()}
    }}finally{if(watch)watch.busy=false}
  },watch?.refresh?120:customerData?.erp?.status==='loading'?1500:Math.min(1500*(attempt+1),6000));
}
async function refreshErp(){
  if(!customerData||erpBusy)return;
  const operation=++erpOpVersion;
  const thread=customerThread,request=customerRequest,email=customerData.email;++erpReadVersion;clearTimeout(customerPollTimer);erpBusy=true;erpError='';renderErp();
  try{const value=await api('/review/threads/'+encodeURIComponent(thread)+'/customer-profile/erp-refresh','POST',{email});if(!customerCurrent(request,thread))return;acceptErp(value);if(value.status!=='loading')await reconcileErpProfile(request,thread);scheduleProfilePoll(request,thread)}
  catch(e){if(customerCurrent(request,thread)){erpError=e.message;renderErp()}}
  finally{if(operation===erpOpVersion){erpBusy=false;renderErp()}}
}
async function linkErp(id,action){
  if(!customerData?.erp||erpBusy)return;
  const edit=erpLinkEdits.get(id)||{};
  if((edit.reason||'').trim().length<8||(action==='confirm'&&!edit.verified)){erpError='请填写至少 8 字的核对依据；确认关联前还需明确勾选已核实客户身份。';renderErp();return}
  const operation=++erpOpVersion;
  const thread=customerThread,request=customerRequest,email=customerData.email,revision=customerData.erp.revision;++erpReadVersion;clearTimeout(customerPollTimer);erpBusy=true;erpError='';renderErp();
  try{const value=await api('/review/threads/'+encodeURIComponent(thread)+'/customer-profile/erp-links/'+encodeURIComponent(id),'PUT',{email,revision,action,reason:edit.reason.trim()});
    if(!customerCurrent(request,thread))return;erpLinkEdits.delete(id);acceptErp(value);await reconcileErpProfile(request,thread);scheduleProfilePoll(request,thread);
  }catch(e){if(customerCurrent(request,thread)){erpError=e.message;renderErp()}}
  finally{if(operation===erpOpVersion){erpBusy=false;renderErp()}}
}

function matchesFormProfile(view,value,message){
  const inquiry=value.inquiry;
  if(!message||!value.form_sender||!value.email||inquiry?.thread_id!==view.thread_id||
      inquiry.latest_message_id!==message||inquiry.email!==value.email)return false;
  const turn=(view.turns||[]).find(t=>t.id===message&&!t.is_support&&t.role!=='support');
  if(!turn||value.form_sender!==(turn.sender||turn.from))return false;
  const row=currentRow(view);
  const listed=row?.latest_customer_message_id===message?viewEmail({to:row.customer}):'';
  return !listed||listed===viewEmail({turns:[turn]})||listed===value.email.toLowerCase();
}
async function loadCustomer(view,force=false){
  const thread=view.thread_id;if(!thread){resetCustomer('此记录没有可关联的客户线程');$('customer-profile-panel').setAttribute('aria-busy','false');return}
  const message=latestMessageId(view);
  if(thread===customerThread&&(customerStaleMessage||preserveCustomerEdit(customerMessage,message)))return;
  const viewKey=inquiryViewKey(view);
  if(!force&&viewKey&&viewKey===customerTurnKey&&(customerData||customerReading)){
    observePhotos(view);renderImageEvidence();
    const source=customerData?.profile.product_summary_sources?.serial_number;
    if(source?.method==='attachment_format'&&!customerEditing&&!customerSaving){
      // The list snapshot and the loaded message can have different attachment metadata.
      renderCompactProduct();renderCandidates();
    }else if(customerData&&conversationValues().serial_number)reflectSerialReading(source);
    return;
  }
  const reload=force&&customerData&&viewKey&&customerTurnKey===viewKey;
  if(reload){
    delete customerData.activation;clearActivation();
    delete customerData.shipment_channel;
    if(!customerEditing&&!customerSaving&&customerData.profile.product_summary_sources?.channel?.method==='metabase_shipment')
      renderDeviceFields(consultationModels(),conversationValues());
    clearTimeout(customerPollTimer);if(!customerSaving)++customerRequest;
    $('customer-error').textContent='';$('customer-retry').disabled=true;
    if(photoWatch){photoWatch.attempt=0;photoWatch.busy=false}
  }else resetCustomer();
  customerThread=thread;customerTurnKey=viewKey;customerMessage=message;customerReading=true;const request=customerRequest,readVersion=erpReadVersion;
  observePhotos(view);
  const cached=customerCache.get(viewKey),expected=viewEmail(view);
  if(!force&&cached&&expected&&cached.email.toLowerCase()===expected){
    customerData=JSON.parse(JSON.stringify(cached));if(customerData.erp)customerData.erp.cached=true;fillCustomer();
    $('customer-auto-status').textContent+=' · 本页缓存，正在核对更新';$('customer-profile-panel').setAttribute('aria-busy','true');
  }
  if(!demo&&!reload&&(!customerData||(!currentInquiry()?.manual&&!consultationModels().length))){
    if(!$('inquiry-pending').textContent)$('inquiry-pending').textContent='正在识别咨询设备…';
    $('inquiry-pending').classList.remove('hidden');
  }
  try{
    if(demo){$('customer-auto-status').textContent='演示未连接客户档案';$('customer-profile-panel').setAttribute('aria-busy','false');return}
    const value=await api('/review/threads/'+encodeURIComponent(thread)+'/customer-profile');
    if(!customerCurrent(request,thread)||customerStaleMessage)return;
    if(preserveCustomerEdit(message,value.inquiry?.latest_message_id))return;
    if((expected&&expected!==value.email?.toLowerCase()&&!matchesFormProfile(view,value,message))||(message&&value.inquiry?.latest_message_id&&message!==value.inquiry.latest_message_id)){
      resetCustomer();$('customer-profile-panel').setAttribute('aria-busy','false');
      $('customer-error').textContent='当前来信已变化，请重新打开核对。';return;
    }
    if(readVersion!==erpReadVersion&&customerData)value.erp=customerData.erp;
    if(customerData&&value.profile.revision<customerData.profile.revision){value.profile=customerData.profile;value.activation=customerData.activation;value.shipment_channel=customerData.shipment_channel}
    if(customerData?.inquiry&&value.inquiry?.revision<customerData.inquiry.revision){value.inquiry=customerData.inquiry;value.activation=customerData.activation;value.shipment_channel=customerData.shipment_channel}
    if(customerEditing||customerSaving){
      customerData={...customerData,erp:value.erp};renderErp();rememberCustomer();$('customer-profile-panel').setAttribute('aria-busy','false');
      const deviceChanged=deviceSnapshot(value)!==deviceSnapshot(customerData);
      if(deviceChanged||value.profile.revision!==customerData.profile.revision){
        if(photoWatch)photoWatch.deferred=true;
        if(productEditBase)productEditBase.refreshOnClose=true;
      }
      if(deviceChanged||value.profile.revision!==customerData.profile.revision)$('customer-error').textContent='资料已有更新，当前编辑保留；保存时将核对版本，或取消并重新载入。';
    }else{customerData=value;fillCustomer()}
    scheduleProfilePoll(request,thread);
  }catch(e){if(customerCurrent(request,thread)&&!customerStaleMessage){if(customerData){customerData.activation={status:'error',reason:e.status===403?'permission_denied':''};syncActivation(conversationValues().serial_number)}$('inquiry-pending').classList.add('hidden');$('customer-auto-status').textContent=customerData?'更新失败，保留本页缓存资料':'资料暂未载入';$('customer-error').textContent=reload?'重新载入失败，已保留当前资料。':e.message;$('customer-retry').classList.remove('hidden');$('customer-profile-panel').setAttribute('aria-busy','false')}}
  finally{if(request===customerRequest){customerReading=false;$('customer-retry').disabled=!!customerStaleMessage&&customerSaving}}
}
async function retryAttachments(view,reading,button){
  const thread=view.thread_id,request=opening,message=latestMessageId(view);
  button.disabled=true;button.textContent='正在重试';button.removeAttribute('title');
  try{
    const value=await mailRead('/review/threads/'+encodeURIComponent(thread)+'/retry-attachments',message,'POST',{
      confirmed:true,message_id:reading.message_id,index:reading.index
    });
    if(request!==opening||selected?.thread_id!==thread||latestMessageId(selected)!==message)return;
    updateIncomingReadings({...selected,attachment_readings:value.attachment_readings});
  }catch(e){
    button.title=e.message;
  }finally{button.textContent='重试';button.disabled=false}
}
// A profile read can finish after the draft's attachment snapshot. Only
// update a uniquely matching file, without claiming the draft used the OCR.
const unusedPhotoLabel='已读取 · 起草时未使用';
function reflectSerialReading(source){
  for(const old of document.querySelectorAll('#thread-messages [data-sn-reminder]')){
    old.textContent=unusedPhotoLabel;delete old.dataset.snReminder;
  }
  if(!['attachment_ocr','attachment_format'].includes(source?.method)||(!source.attachment&&!Number.isInteger(source.index))||!source.message_id)return;
  const files=Array.from(document.querySelectorAll('#thread-messages [data-file]')).filter(
    btn=>btn.dataset.message===source.message_id&&(Number.isInteger(source.index)?Number(btn.dataset.file)===source.index:btn.textContent===source.attachment));
  if(files.length!==1)return;
  const node=files[0].parentElement.querySelector('.inbound-reading');
  if(node?.dataset.unused==='true'&&source.message_id===latestMessageId(selected)&&selected?.thread_id===pendingThreadId){
    node.dataset.snReminder='true';node.textContent=unusedPhotoLabel+'，SN 已补入资料，请勿重复索取';
  }else if(node&&(!node.dataset.state||['pending','processing'].includes(node.dataset.state))){
    node.dataset.state='read';node.textContent='已读取';
  }
}
function renderAttachmentReadings(view,readings){
  if(selected?.thread_id!==view.thread_id||!Array.isArray(readings))return;
  const files=new Map(readings.filter(hasFileKey).map(r=>[fileKey(r),r]));
  for(const btn of document.querySelectorAll('#thread-messages [data-file]')){
    const reading=files.get(JSON.stringify([btn.dataset.message,Number(btn.dataset.file)]));
    if(!reading)continue;
    const node=btn.parentElement.querySelector('.inbound-reading');
    const labels={read:'已读取',pending:'尚待读取',processing:'正在读取',unsupported:'不支持解析',retryable_error:'读取暂时失败',failed:'无法解析'};
    node.dataset.state=reading.status;node.removeAttribute('title');
    delete node.dataset.snReminder;
    node.dataset.unused=String(reading.status==='read'&&reading.used_for_draft===false);
    node.textContent=node.dataset.unused==='true'?unusedPhotoLabel:['retryable_error','failed'].includes(reading.status)&&timedOutReading(reading)?'读取超时':labels[reading.status]||'';
    if(['failed','unsupported','retryable_error'].includes(reading.status)&&reading.error)node.title=reading.error;
    if(imageFile(reading)||reading.image_evidence)node.removeAttribute('title');
    if(reading.status==='retryable_error'&&reading.retryable===true){
      const retry=document.createElement('button');retry.type='button';retry.className='button subtle file-retry';retry.textContent='重试';
      retry.setAttribute('aria-label','重新读取附件 '+(reading.filename||''));retry.onclick=()=>retryAttachments(view,reading,retry);
      node.append(' ',retry);
    }
  }
}
function mergeAttachmentReading(readings,reading){
  const keyed=hasFileKey(reading);
  let index=keyed?readings.findIndex(r=>hasFileKey(r)&&fileKey(r)===fileKey(reading)):-1;
  if(index<0&&reading.filename){
    // Legacy rows may lack a message ID or part index. Require a unique match.
    const matches=readings.flatMap((r,i)=>r.filename===reading.filename&&(!keyed||!hasFileKey(r))&&
      (!r.message_id||!reading.message_id||r.message_id===reading.message_id)&&
      (!Number.isInteger(r.index)||!Number.isInteger(reading.index)||r.index===reading.index)?[i]:[]);
    if(matches.length===1)index=matches[0];
  }
  // A status update (including a rewrite preview) cannot change what the selected draft used.
  const {used_for_draft,image_used_facts,draft_reading_status,...update}=reading;
  if(!update.message_id)delete update.message_id;
  if(!Number.isInteger(update.index)||update.index<0)delete update.index;
  const merged={...readings[index],...update};
  readings[index<0?readings.length:index]=merged;
  return merged;
}
updateIncomingReadings=function(view){
  if(selected?.thread_id===view.thread_id&&latestMessageId(selected)===latestMessageId(view)&&Array.isArray(view.attachment_readings)){
    const readings=[...imageRows(selected.attachment_readings)];
    const updated=imageRows(view.attachment_readings).map(r=>mergeAttachmentReading(readings,r));
    selected.attachment_readings=readings;renderAttachmentReadings(selected,updated);observePhotos(selected);
    if(customerData&&!customerReading&&!customerEditing&&!customerSaving&&updated.some(r=>imageFile(r)||r.image_evidence)){renderCompactProduct();renderImageEvidence()}
    if(customerData&&conversationValues().serial_number)reflectSerialReading(customerData.profile.product_summary_sources.serial_number);
  }
};
// A saved snapshot may be readable while its draft revision is still being checked.
// Never label that snapshot, a history event or an older customer turn as current.
function triageTurn(view){
  if(!view?.thread_id||!view.id||view.stale||view.historical||view.localReply||
      ['notice','no_reply','replied'].includes(view.reply_state))return '';
  const last=view.turns?.findLast(t=>!t.is_support&&t.role!=='support')?.id;
  const message=view.latest_customer_message_id||last;
  if(!message||(last&&last!==message))return '';
  return JSON.stringify([view.thread_id,message,view.id]);
}
showThread=function(view){
  const scores=document.getElementById('draft-triage');
  if(scores&&scores.dataset.turn!==triageTurn(view))scores.remove();
  watchPresence(view);originalShowThread(view);void readTurnPriority();renderContact();renderAttachmentReadings(view,view.attachment_readings);if(view.reply_state==='notice'||view.historical){resetCustomer();$('customer-profile-panel').setAttribute('aria-busy','false')}
  else if(!view.fromList||customerCache.has(inquiryViewKey(view)))loadCustomer(view)};
function reloadStaleCustomer(){
  const message=customerStaleMessage;
  resetCustomer();
  if(selected&&latestMessageId(selected)===message)return loadCustomer(selected,true);
  $('customer-profile-panel').setAttribute('aria-busy','false');
  $('customer-error').textContent='请重新打开此会话，载入最新来信后再编辑资料。';
}
$('customer-retry').onclick=()=>selected&&!customerSaving&&(customerStaleMessage?reloadStaleCustomer():loadCustomer(selected,true));
$('customer-edit').onclick=()=>startProductEdit();
function finishProductEdit(){
  if(customerStaleMessage)return reloadStaleCustomer();
  const refresh=productEditBase?.refreshOnClose;productEditBase=null;fillCustomer();$('customer-error').textContent='';
  if(refresh&&!photoWatch&&selected){void loadCustomer(selected,true);return}
  if(photoWatch?.deferred){photoWatch.deferred=false;photoWatch.refresh=true;scheduleProfilePoll(customerRequest,customerThread)}
}
$('customer-edit-cancel').onclick=()=>{if(!customerSaving)return finishProductEdit()};
$('customer-profile-save').onclick=async()=>{
  if(!customerData||!customerEditing||customerSaving||customerStaleMessage||!productEditBase)return;
  const thread=customerThread,request=customerRequest,current=customerData,base=productEditBase;
  const changed=Object.fromEntries(customerKeys.filter(k=>$('customer-'+k).value!==base.values[k]).map(k=>[k,$('customer-'+k).value]));
  if(!Object.keys(changed).length){finishProductEdit();return}
  if(!base.target&&Object.hasOwn(changed,'channel')&&base.shipmentOnly?.length){
    changed.channel=purchaseChannels(changed.channel).split('、').filter(v=>v&&!base.shipmentOnly.includes(v)).join('、');
  }
  const fields=base.target?{}:Object.fromEntries(Object.entries(changed).filter(([key])=>key!=='product'));
  const purchases=(current.profile.purchases||[]).map(row=>row.id===base.target?{id:row.id,...changed}:{id:row.id});
  if(!Number.isInteger(base.inquiryRevision)){$('customer-error').textContent='请重新载入会话后再保存资料';$('customer-retry').classList.remove('hidden');return}
  const payload={revision:current.profile.revision,inquiry_revision:base.inquiryRevision,confirmed:true,email:current.email,fields,purchases};
  if(!base.target&&Object.hasOwn(changed,'product')){
    if(!Number.isInteger(base.inquiryRevision)){$('customer-error').textContent='请重新载入会话后再更正咨询型号';$('customer-retry').classList.remove('hidden');return}
    payload.inquiry={revision:base.inquiryRevision,models:changed.product.split(/[、,，\n]/).map(v=>v.trim()).filter(Boolean)};
  }
  customerSaving=true;customerEditMode(true);$('customer-error').textContent='';
  try{
    await api('/review/threads/'+encodeURIComponent(thread)+'/customer-profile','PUT',payload);
    if(!customerCurrent(request,thread))return;
    ++erpReadVersion;customerCache.delete(customerTurnKey);notify('资料已保存');
    if(customerStaleMessage)return;
    customerSaving=false;productEditBase=null;customerEditMode(false);
    await loadCustomer(selected,true);
  }catch(e){if(customerCurrent(request,thread)){
    if(customerStaleMessage)notify(e.message);
    else{$('customer-error').textContent=e.message+'；当前修改保留。';$('customer-retry').classList.remove('hidden')}
  }}
  finally{if(customerCurrent(request,thread)){customerSaving=false;customerEditMode(customerEditing)}}
};
$('extract-profile-files').onclick=async()=>{
  if(!customerData||customerEditing||customerSaving||customerStaleMessage)return;
  const thread=customerThread,request=customerRequest;customerSaving=true;customerEditMode(false);
  $('customer-error').textContent='正在读取当前线程附件并补充资料，已有信息和人工修改会保留…';
  try{const value=await api('/review/threads/'+encodeURIComponent(thread)+'/customer-profile/extract','POST');if(!customerCurrent(request,thread))return;customerSaving=false;await loadCustomer(selected,true)}
  catch(e){if(customerCurrent(request,thread)&&!customerStaleMessage)$('customer-error').textContent=e.message}
  finally{if(customerCurrent(request,thread)){customerSaving=false;customerEditMode(false)}}
};
// Deep lists use the local mirror only. Never replace a mounted editor with a
// list summary, infer removal from a cache miss, or move the user's scroll anchor.
syncVisibleRows=async()=>{
  if(paging||dispositionBusy||bindingDraft||uploading||removing)return;
  const list=$('draft-list'),rect=list.getBoundingClientRect(),view=selected;
  const epoch=opening,version=listVersion,wanted=tab;
  const identity=(box,id)=>JSON.stringify([box?.id||'',id]);
  const groups=new Map(),byRow=new Map(rows.map(row=>[rowKey(row),row]));
  function add(box,id){
    if(!id||isUnified()&&!liveBox(box))return;
    if(!groups.has(box))groups.set(box,new Set());
    groups.get(box).add(id);
  }
  if(view?.thread_id)add(inbox,view.thread_id);
  for(const button of list.querySelectorAll('[data-id]')){
    const pos=button.getBoundingClientRect(),row=byRow.get(button.dataset.key);
    if(pos.bottom>rect.top&&pos.top<rect.bottom)add(isUnified()?rowMailbox(row):inbox,button.dataset.id);
  }
  if(!groups.size)return;
  const fresh=new Map();
  await Promise.all([...groups.entries()].map(async ([box,ids])=>{
    const data=await api('/review/mailbox/visible','POST',{thread_ids:[...ids].slice(0,100)},box);
    for(const item of data.items||[])if(ids.has(item.thread_id))fresh.set(identity(box,item.thread_id),item);
  }));
  if(version!==listVersion||epoch!==opening||wanted!==tab||busy||savePromise||dispositionBusy)return;
  const freshRow=row=>fresh.get(identity(isUnified()?rowMailbox(row):inbox,row.thread_id));
  for(const row of rows){
    const item=freshRow(row);
    if(!item||row.disposition?.active)continue;
    if(row.gmail_history_id&&item.gmail_history_id&&/^\d+$/.test(row.gmail_history_id)&&/^\d+$/.test(item.gmail_history_id)&&
        BigInt(row.gmail_history_id)>BigInt(item.gmail_history_id))continue;
    // A visible-row refresh can observe the next incoming turn before a full list reload.
    if(item.latest_customer_message_id&&item.latest_customer_message_id!==row.latest_customer_message_id)
      Object.assign(row,{business_priority:null,priority_reason:'',priority_source:null,priority_revision:''});
    for(const field of ['reply_state','draft_id','has_supplement_draft','customer_received_ms','channel','channel_label','deadline_ms','phone_hit','priority','can_send','channel_reason','channel_url','has_agent_draft','latest_customer_message_id','last_reply_message_id','gmail_history_id','disposition']){
      if(Object.hasOwn(item,field))row[field]=item[field];
    }
  }
  const selectedRow=rows.find(row=>sameInboxRow(row)&&row.thread_id===view?.thread_id);
  const current=selectedRow||fresh.get(identity(inbox,view?.thread_id));
  if(view&&view===selected&&view.thread_id===customerThread&&fresh.has(identity(inbox,view.thread_id))&&!customerStaleMessage)
    preserveCustomerEdit(customerMessage,current?.latest_customer_message_id);
  if(view&&view===selected&&current&&fresh.has(identity(inbox,view.thread_id))&&(view.revision||view.localReply)){
    const changed=latestMessageId(view)&&current.latest_customer_message_id&&latestMessageId(view)!==current.latest_customer_message_id;
    const ignored=current.disposition?.active||current.reply_state==='no_reply';
    if(ignored||changed||current.reply_state==='notice'||(current.reply_state==='replied'&&!view.manual_supplement)){
      // blockOriginal can mark the view stale, which prevents further captures.
      const baselineBody=replyRecord?replyRecord.fields.body:draftText(view);
      const bodyChanged=$('editor').value!==baselineBody;
      const hasRealDirty=copiesDirty()||featureDirty()||(view.localReply
        ? (view.localEdited||!!replyRecord?.pending)&&hasReplyContent($('editor').value)&&bodyChanged
        : !view.preparing&&!!view.revision&&bodyChanged);
      try{
        // Reuse this edit unless another tab replaced it or the last input is still unrecorded.
        let canPause=replyRecord?.pending&&readRecord(replyRecord.key)?.editId===replyRecord.editId;
        if(!view.stale&&hasRealDirty&&(!canPause||bodyChanged)){
          canPause=captureRecord('reply','body')||canPause;
        }
        if(canPause&&!replyRecord.paused){
          clearTimeout(journalTimers.get(replyRecord.key));
          noteRecord(patchRecord(replyRecord.key,{paused:true,message:'对话已有新来信或状态变更，未保存的本机编辑已保留副本，请先核对最新内容。'}));
        }
      }catch{recordFailure('reply')}
      if(currentOriginal(pendingOriginal)&&blockOriginal(pendingOriginal,changed?'newer_customer_message':current.reply_state==='replied'?'already_replied':'not_replyable'))paintThreadMessages(view);
      if(view.localReply&&!view.stale){++opening;$('drafting-indicator').classList.add('hidden')}
      view.stale=true;view.noReplyConflict=!!ignored;view.listConflict=!ignored;
      detailCache.delete('drafts:'+view.thread_id);detailCache.delete('saved-snapshot:'+view.thread_id);
      cancelSkip();stopPresence();updateSend();showQuality(view);
    }
  }
  if(view===selected&&current){if(view?.stale)resetPriorityPanel();renderContact();updateSend()}
  const byKey=new Map(rows.map(row=>[rowKey(row),row]));
  for(const button of list.querySelectorAll('[data-key]')){
    const row=byKey.get(button.dataset.key);
    if(row&&freshRow(row)){
      const stamp=button.querySelector('time');if(stamp)stamp.textContent=customerTime(row.customer_received_ms);
      const badges=button.querySelector('.mail-badges');if(badges)badges.outerHTML=mailBadges(row);
    }
  }
};
async function bindReplyMailbox(row,ticket){
  const box=rowMailbox(row);
  if(!box){
    explicitMailboxPick=true;stopPresence();emptyQueueSelection();replyBinding=null;
    notify('此邮件的邮箱授权或版本已变化，请刷新列表。');
    void refreshBoxes().catch(()=>{});return false;
  }
  if(boxEqual(inbox,box)&&status.mailbox?.toLowerCase()===box.email.toLowerCase()){
    replyBinding=box;return true;
  }
  if(fileTransactions||storageFailures.has('reply')||editingProfile()||customerSaving||bindingDraft){
    notify('当前操作尚未完成，请核对后再切换。');return false;
  }
  if(write&&boxEqual(write.box,inbox)){write.preferences=settingsData;write.capabilities=channels}
  stopPresence();++inboxEpoch;emptyQueueSelection();replyBinding=null;approval=null;
  $('thread-subject').textContent='正在核实原收件邮箱…';
  const epoch=opening;
  try{
    const nextStatus=await api('/review/status','GET',undefined,box);
    if(ticket!==selectionVersion||opening!==epoch)return false;
    if(nextStatus.mailbox?.toLowerCase()!==box.email.toLowerCase()||!liveBox(box)||nextStatus.user?.id!==status.user?.id)
      throw Error('原收件邮箱未能核实，请刷新。');
    inbox=box;status=nextStatus;replyBinding=box;automation={};healthReadFailed=false;checkedTime=null;healthMessage='';
    detailCache.clear();customerCache.clear();channels=null;settingsData=null;manualRewriteLanguage=null;
    mailboxChooser();void mailToolsStart();void refreshAutomation();startPolling();
    return true;
  }catch(e){
    if(ticket===selectionVersion&&opening===epoch){emptyQueueSelection();notify(e.message)}
    return false;
  }
}
$('mail-source-filter').onchange=async()=>{
  if(!isUnified())return;
  const url=new URL(location.href);
  if(sourceFilter()==='all')url.searchParams.delete('source');else url.searchParams.set('source',sourceFilter());
  history.replaceState(null,'',url.href);
  return applyUnifiedFilters();
};
applyUnifiedFilters=async()=>{
  ++selectionVersion;clearTimeout(queryTimer);++listVersion;
  paging=false;next='';rows=[];pageFailed=false;$('draft-list').scrollTop=0;renderList();
  if(tab==='archive')resetArchiveExport();
  const changingSource=sourceFilter()!=='all'&&inbox?.id!==sourceFilter();
  const keepEditor=changingSource
    ? storageFailures.has('reply')||fileTransactions||savePromise||customerSaving||editingProfile()||(dirty()&&(!replyRecord||replyRecord.fields.body!==$('editor').value))
    : protectEditor();
  const keep=keepEditor||busy||uploading||removing||bindingDraft||dispositionBusy||rewritePending;
  if(!keep){stopPresence();emptyQueueSelection();replyBinding=null}
  const ticket=selectionVersion;
  await load();
  if(!explicitMailboxPick&&!keep&&ticket===selectionVersion&&!selected&&rows.length&&tab==='drafts')await openRow(rows[0].thread_id,rows[0]);
};
openRow=async function(id,rowHint=null,afterMissing=false){
  if(fileTransactions||storageFailures.has('reply')||busy||navigating||uploading||removing||savePromise||dispositionBusy)return;
  const listed=rowHint||rows.find(row=>(row.thread_id||row.id)===id);
  // Visible-row synchronization may update the backing list during the mailbox check.
  const target=listed?{...listed}:null;
  rowHint=target;
  if(isUnified()){
    const ticket=++selectionVersion;
    if(!target||target.thread_id!==id||!await bindReplyMailbox(target,ticket)||ticket!==selectionVersion)return;
    explicitMailboxPick=false;rowHint=target;
  }
  const sameTurn=!target?.latest_customer_message_id||target.latest_customer_message_id===latestMessageId(selected);
  const active=pendingOriginal;
  if(!afterMissing&&target?.latest_customer_message_id&&active?.thread_id===id&&sameTurn&&currentOriginal(active)&&
      !active.conflict&&!active.error&&!selected.stale&&!target.disposition?.active&&
      (!target.reply_state||target.reply_state==='pending')&&target.gmail_history_id===active.history&&
      active.language===replyLanguageChoice(selected)&&(active.preparing||active.retryAt>Date.now())){
    $('board').classList.add('mobile-open');return;
  }
  if(selected?.thread_id===id&&sameTurn&&selected.verifying){if(selected.verificationError)return $('verify-draft').click();return}
  if(selected?.thread_id===id&&sameTurn&&!afterMissing&&!active?.error&&!active?.conflict&&(selected.revision&&!selected.stale&&replyRecord||protectEditor()||customerEditing||sameTurn&&rewritePending)){
    $('board').classList.add('mobile-open');return;
  }
  clearDraftDetails();resetCustomer();
  try{return await originalOpenRow(id,rowHint,afterMissing)}
  finally{if(!selected&&pendingThreadId===id){resetCustomer();$('customer-profile-panel').setAttribute('aria-busy','false')}}
};
// The opening row may show a read-only mirror before Gmail returns. Restore a
// matching working revision directly; uncertain predecessors keep the comparison.
const displayFromServer=displayOpeningReply;
displayOpeningReply=function(v){
  if(replyRecord?.pending&&selected?.localReply&&v.revision&&v.id===replyRecord.draft?.id&&v.thread_id===selected.thread_id&&latestMessageId(v)===latestMessageId(selected)){
    showDraft(v);return;
  }
  displayFromServer(v);
  if(replyRecord?.pending)noteRecord(replyRecord);
};
const handleBodyInput=$('editor').oninput;
$('editor').oninput=event=>{handleBodyInput(event);captureRecord('reply','body')};
const originalChangeTab=changeTab;
changeTab=async function(value){
  if((value==='calls'||socialTab(value)||chatTab(value))&&(storageFailures.size||fileTransactions||bindingDraft||customerSaving||editingProfile()||rewritePending||write?.busy)){
    return notify('当前有尚未落盘的修改或进行中的操作，请处理后再切换栏目。');
  }
  if(busy||navigating||uploading||removing||savePromise||dispositionBusy)return;
  if(value===tab&&selected&&(protectEditor()||customerEditing||rewritePending))return load(false,true);
  ++selectionVersion;clearDraftDetails();resetCustomer();$('customer-profile-panel').setAttribute('aria-busy','false');return originalChangeTab(value);
};
// Historical search reads only the selected local mailbox, one bounded slice per request.
let historySearchEpoch=0,historyCursor=null,historySearchBusy=false;
function resetHistorySearch(){
  ++historySearchEpoch;historyCursor=null;historySearchBusy=false;
  $('history-text-hits').replaceChildren();$('history-text-original').replaceChildren();
  $('history-text-more').classList.add('hidden');$('history-text-status').textContent='';
}
$('history-fulltext-open').onclick=()=>{
  resetHistorySearch();
  const selector=$('history-text-box');selector.replaceChildren();
  for(const box of boxList().filter(boxValid))selector.add(new Option(box.email,box.id));
  if(inbox&&liveBox(inbox))selector.value=inbox.id;
  if(!selector.value)return notify('请选择可用邮箱。');
  $('history-fulltext').showModal();
};
$('history-text-close').onclick=()=>$('history-fulltext').close();
$('history-fulltext').addEventListener('close',resetHistorySearch);
$('history-text-box').onchange=resetHistorySearch;$('history-text-query').oninput=resetHistorySearch;
async function searchHistoryText(more){
  if(historySearchBusy)return;
  if(!more)resetHistorySearch();
  const dialog=$('history-fulltext'),epoch=historySearchEpoch;
  const box=boxList().find(b=>b.id===$('history-text-box').value&&boxValid(b));
  const actor=status.user?.id,query=$('history-text-query').value.trim();
  const current=()=>dialog.open&&epoch===historySearchEpoch&&actor===status.user?.id&&liveBox(box);
  if(!box||!actor||!query)return;
  historySearchBusy=true;
  const statusLine=$('history-text-status'),button=$('history-text-more');
  statusLine.textContent='正在查找本机原文…';button.disabled=true;
  try{
    let cursor=more?historyCursor:null,scanned=0;
    const before=$('history-text-hits').childElementCount;
    do{
      const params=new URLSearchParams({q:query,...(cursor||{})});
      const data=await api('/review/history-text/search?'+params,'GET',undefined,box,actor);
      if(!current())return;
      for(const hit of data.results){
        const open=document.createElement('button');open.className='button subtle';open.type='button';
        open.textContent=hit.subject+(hit.version?' · 留存版本':'');
        open.onclick=async()=>{
          const output=$('history-text-original');const request=String(Number(output.dataset.request||0)+1);
          output.dataset.request=request;output.textContent='正在读取本机原文…';
          try{
            const args=new URLSearchParams({thread:hit.thread,version:hit.version});
            const doc=await api('/review/history-text/original?'+args,'GET',undefined,box,actor);
            if(!current()||output.dataset.request!==request)return;
            output.replaceChildren();
            const notes=document.createElement('details'),heading=document.createElement('summary');
            heading.textContent='查看本地摘要';notes.append(heading);output.append(notes);
            let loaded=false;
            notes.ontoggle=async()=>{
              if(!notes.open||loaded)return;loaded=true;
              try{
                const info=doc.history||(await api('/review/history-text/original?'+args+'&summarize=true','GET',undefined,box,actor)).history;
                if(!current()||output.dataset.request!==request)return;
                if(!info?.items?.length){notes.append('摘要暂不可用，可查看下方原信。');return}
                for(const item of info.items){
                  const line=document.createElement('p'),source=document.createElement('button');
                  line.textContent=(item.support?'客服':'来信')+' · '+item.date+' '+item.quotes.map(q=>q.kind+'：'+q.text).join('　');
                  source.textContent='原信';source.type='button';source.className='button subtle';
                  source.onclick=()=>{const target=Array.from(output.children).find(x=>x.dataset.messageId===item.message_id);
                    if(target){target.open=true;target.scrollIntoView({block:'nearest'})}};
                  line.append(' ',source);notes.append(line);
                }
              }catch(e){if(current())notes.append('摘要暂不可用，可查看下方原信。')}
            };
            if(doc.raw_available){
              const source=document.createElement('a');source.textContent='下载本地 Gmail 源记录';source.download='gmail-source.json';
              source.href=mailboxUrl('/review/history-text/source?'+args,box);output.append(source);
            }
            for(const t of doc.view.turns||[]){
              const section=document.createElement('details'),title=document.createElement('summary'),body=document.createElement('pre');
              title.textContent=(t.sender||t.from||'')+' · '+(t.date||'')+' · '+(t.subject||hit.subject);
              body.textContent=t.body||'';section.dataset.messageId=t.id;section.open=t.id===hit.message;section.append(title,body);
              for(const file of t.attachments||[]){const name=document.createElement('p');name.textContent='附件：'+file.filename;section.append(name)}
              output.append(section);
            }
          }catch(e){if(current()&&output.dataset.request===request)output.textContent=e.message}
        };
        $('history-text-hits').append(open);
      }
      scanned+=data.scanned||0;
      historyCursor=data.cursor;
      statusLine.textContent='已检查 '+scanned+' 条本机记录，找到 '+$('history-text-hits').childElementCount+' 条。';
      if(!historyCursor||$('history-text-hits').childElementCount-before>=12)break;
      if(JSON.stringify(historyCursor)===JSON.stringify(cursor))throw Error('检索进度未更新，请重新查找。');
      cursor=historyCursor;
      await new Promise(resolve=>setTimeout(resolve,60));
    }while(current());
    if(!current())return;
    button.classList.toggle('hidden',!historyCursor);
    statusLine.textContent='找到 '+$('history-text-hits').childElementCount+' 条会话记录'+(historyCursor?'，可继续查找。':'，已查完。');
  }catch(e){if(current())statusLine.textContent=e.message}
  finally{if(epoch===historySearchEpoch){historySearchBusy=false;button.disabled=false}}
}
$('history-text-form').onsubmit=e=>{e.preventDefault();void searchHistoryText(false)};
$('history-text-more').onclick=()=>{if(historyCursor)void searchHistoryText(true)};

const originalRefresh=$('refresh').onclick;
let refreshingList=false;
$('refresh').onclick=async()=>{
  if(busy||paging||refreshingList)return;
  refreshingList=true;
  try{
    const list=protectEditor()||customerEditing||rewritePending?load(false,true):originalRefresh();
    await Promise.all([list,mailboxDirectory&&currentBox()?refreshAutomation():null]);
  }finally{refreshingList=false}
};

showRecord=function(view){
  originalShowRecord(view);
  for(const event of view.events||[]){if(event.action!=='sent')continue;
    const tracking=event.data.tracking_status;
    const text=!tracking?.active?'此邮件未启用工作台打开追踪':tracking.opened?'检测到打开 · '+date(tracking.opened)+' · '+tracking.count+' 次图片加载（不等同于阅读次数）':'尚未检测到打开（不代表未读）';
    const node=document.createElement('div');node.className='tracking-status';node.textContent=text;$('record-panel').appendChild(node);
  }
};

// Unified safe preview for incoming files and composer uploads.
openAttachment=async function(thread,message,index,button){
  if(demo)return notify('示例不包含真实附件');const version=++previewVersion;button.disabled=true;
  const base=thread==='upload'?'/review/uploads/'+encodeURIComponent(message):'/review/threads/'+encodeURIComponent(thread)+'/messages/'+encodeURIComponent(message)+'/attachments/'+index;
  const filename=(button.textContent||'').trim();
  const incomingVideo=thread!=='upload'&&(['video/mp4','video/quicktime','video/webm'].includes(button.dataset?.mime)||
    (/\.(mp4|mov|webm)$/i.test(filename)));
  try{const value=incomingVideo?{kind:'video',filename,url:base+'?inline_video=true'}:await mailRead(base+'/preview',message);
    if(version!==previewVersion)return;
    button.closest?.('.inbound-file')?.querySelector('.preview-feedback')?.replaceChildren();
    $('attachment-name').textContent=value.filename;$('attachment-download').href=mailboxUrl(base);$('attachment-download').download=value.filename;
    for(const key of ['attachment-text','attachment-image','attachment-pager','attachment-video'])$(key).classList.add('hidden');
    releasePreviewVideo();
    if(value.kind==='pdf'){pdfPreview={base,pages:value.pages,page:0};$('attachment-pager').classList.remove('hidden');showPdfPage()}
    else if(value.kind==='video'){
      const play=$('attachment-play'),video=$('attachment-video'),url=mailboxUrl(value.url);
      play.classList.remove('hidden');
      play.onclick=()=>{
        if(version!==previewVersion)return;
        play.classList.add('hidden');video.classList.remove('hidden');video.src=url;
        video.play().catch(e=>{
          if(version===previewVersion&&e.name!=='AbortError'){
            $('attachment-text').textContent='视频无法播放，可下载原文件。';$('attachment-text').classList.remove('hidden');
          }
        });
      };
    }
    else if(['image','raster'].includes(value.kind)){
      $('attachment-image').src=mailboxUrl(base+(value.kind==='raster'?'/preview?page=0':''));$('attachment-image').classList.remove('hidden');
      // The preview may make a previously missing original available locally.
      if(thread!=='upload'&&thread===customerThread&&message===latestMessageId(selected)&&photoWatch&&
          (customerData?.image_evidence?.version===1||!customerData?.inquiry?.sn_manual&&(!customerData||!conversationValues().serial_number))){
        photoWatch.refresh=true;
        if(customerData&&!customerReading&&!photoWatch.busy&&!erpBusy)scheduleProfilePoll(customerRequest,thread);
      }
    }
    else{$('attachment-text').textContent=value.text||'文件没有可显示的文字。';$('attachment-text').classList.remove('hidden')}
    if(!$('attachment-dialog').open)$('attachment-dialog').showModal();
  }catch(e){
    if(version!==previewVersion)return;
    const node=button.closest?.('.inbound-file')?.querySelector('.preview-feedback');
    if(node){const link=document.createElement('a');link.href=mailboxUrl(base);link.download='';link.textContent='下载原文件';
      node.replaceChildren('预览失败 · ',link);node.title=e.message;
    }else notify(e.message);
  }finally{button.disabled=false}
};
function releasePreviewVideo(){
  const video=$('attachment-video');
  const play=$('attachment-play');play.onclick=null;play.classList.add('hidden');
  if(video.src){
    video.pause();
    video.removeAttribute('src');
    video.load();
  }
}
const originalCloseAttachment=closeAttachment;
closeAttachment=()=>{releasePreviewVideo();originalCloseAttachment()};
$('attachment-close').onclick=closeAttachment;

$('tracking-help').onclick=()=>$('tracking-dialog').showModal();$('tracking-close').onclick=()=>$('tracking-dialog').close();
$('current-user').onclick=()=>$('my-password').onclick();
$('profile-logout').onclick=()=>{$('profile-dialog').close();$('logout').onclick()};

// The inbox and detail use the effective score of one exact incoming message.
let priorityPanel=null;
function priorityKey(){
  const message=latestMessageId(selected);
  if(!isUnified()||tab!=='drafts'||!liveBox(inbox)||!message||!selected?.thread_id||
      selected.stale||selected.historical||selected.disposition?.active||
      ['notice','replied','no_reply'].includes(selected.reply_state))return '';
  return JSON.stringify([inbox.id,inbox.revision,selected.thread_id,message]);
}
function resetPriorityPanel(){
  priorityPanel=null;
  $('turn-priority').classList.add('hidden');
  $('priority-choice').value='';$('priority-note').value='';
}
syncPriorityPanel=()=>{
  const panel=priorityPanel;
  if(!panel||panel.key!==priorityKey()||panel.loading||panel.saving)return;
  const row=rows.find(r=>r.mailbox_id===panel.box.id&&r.thread_id===panel.thread);
  if(!row)return;
  if(row.latest_customer_message_id!==panel.message){resetPriorityPanel();return}
  if(panel.editing){
    if((row.priority_revision||'')!==(panel.data?.priority_revision||'')){
      panel.conflict=true;panel.error='本封来信的评分已变化，请重新核对。';paintPriority(panel);
    }
  }else if(!panel.error){
    panel.data=row;paintPriority(panel);
  }
};
function paintPriority(panel){
  const data=panel.data,n=data&&businessPriority(data);
  $('turn-priority').classList.remove('hidden');
  $('turn-priority-value').textContent=data?(n?n+'/5':'待评分'):'';
  $('priority-reason').textContent=data?.priority_reason||'';
  const safety={active:'当前安全风险',history:'历史安全警示'};
  const due=customerTime(data?.priority_deadline_ms);
  $('priority-context').textContent=[data&&n?(data.priority_source==='manual'?'人工纠正':'自动评分'):'',
    data?.priority_action,due?'截止 '+due:'',safety[data?.priority_safety]].filter(Boolean).join(' · ');
  $('priority-status').textContent=panel.error||(panel.loading?'正在核对本轮评分…':'');
  $('priority-edit').classList.toggle('hidden',!data||panel.editing||panel.loading||!!panel.error);
  $('priority-form').classList.toggle('hidden',!panel.editing);
  $('priority-auto').classList.toggle('hidden',data?.priority_source!=='manual');
  $('priority-reload').classList.toggle('hidden',!panel.error);
  for(const id of ['priority-choice','priority-note','priority-save','priority-auto','priority-cancel'])
    $(id).disabled=panel.saving||panel.loading||(panel.conflict&&['priority-save','priority-auto'].includes(id));
}
async function readTurnPriority(force=false){
  if($('details-panel').classList.contains('hidden'))return;
  const key=priorityKey();
  if(!key){resetPriorityPanel();return}
  let panel=priorityPanel;
  if(panel?.key!==key){
    const row=rows.find(r=>sameInboxRow(r)&&r.thread_id===selected.thread_id&&r.latest_customer_message_id===latestMessageId(selected));
    panel=priorityPanel={key,box:inbox,thread:selected.thread_id,message:latestMessageId(selected),data:row};
  }else if(!force||panel.loading||panel.saving)return;
  panel.loading=true;panel.error='';paintPriority(panel);
  try{
    const data=await api('/review/threads/'+encodeURIComponent(panel.thread)+'/priority?message_id='+encodeURIComponent(panel.message),'GET',undefined,panel.box);
    if(priorityPanel!==panel||priorityKey()!==key)return;
    if(data.message_id!==panel.message)throw Error('评分所属来信已变化，请重新核对。');
    panel.data=data;panel.conflict=false;
    const row=rows.find(r=>r.mailbox_id===panel.box.id&&r.thread_id===panel.thread&&r.latest_customer_message_id===panel.message);
    if(row&&['business_priority','priority_reason','priority_revision','priority_deadline_ms'].some(k=>row[k]!==data[k]))await load();
  }catch(e){
    if(priorityPanel!==panel||priorityKey()!==key)return;
    panel.error=e.message;panel.conflict=true;
  }finally{
    if(priorityPanel===panel&&priorityKey()===key){panel.loading=false;paintPriority(panel)}
  }
}
$('show-details').addEventListener('click',()=>void readTurnPriority());
$('close-details').addEventListener('click',resetPriorityPanel);
$('priority-reload').onclick=()=>void readTurnPriority(true);
$('priority-edit').onclick=()=>{
  const panel=priorityPanel;
  if(!panel?.data||panel.key!==priorityKey()||panel.loading)return;
  panel.editing=true;
  $('priority-choice').value=String(businessPriority(panel.data)??'');
  $('priority-note').value=panel.data.priority_source==='manual'?panel.data.priority_reason||'':'';
  paintPriority(panel);$('priority-choice').focus();
};
$('priority-cancel').onclick=()=>{
  if(!priorityPanel)return;
  priorityPanel.editing=false;paintPriority(priorityPanel);
};
async function saveTurnPriority(restore){
  const panel=priorityPanel;
  if(!panel?.editing||panel.saving||panel.loading||panel.conflict||panel.key!==priorityKey())return;
  const reason=$('priority-note').value.trim(),priority=Number($('priority-choice').value);
  if(!restore&&(!reason||priority<1||priority>5)){panel.error='请选分并填写本封来信的依据。';paintPriority(panel);return}
  panel.saving=true;panel.error='';paintPriority(panel);
  try{
    const data=await api('/review/threads/'+encodeURIComponent(panel.thread)+'/priority','PUT',
      {message_id:panel.message,revision:panel.data.priority_revision||'',priority:restore?null:priority,reason:restore?'恢复自动评分':reason},panel.box);
    if(data.message_id!==panel.message)throw Error('评分所属来信已变化，请重新核对。');
    if(priorityPanel===panel&&panel.key===priorityKey()){panel.data=data;panel.editing=false}
    // An acknowledged change still belongs in the list if its detail panel has closed.
    if(tab==='drafts'&&liveBox(panel.box))await load();
  }catch(e){
    if(priorityPanel!==panel||panel.key!==priorityKey())return;
    panel.error=e.message;panel.conflict=true;
  }finally{
    if(priorityPanel===panel&&panel.key===priorityKey()){panel.saving=false;paintPriority(panel)}
  }
}
$('priority-form').onsubmit=e=>{e.preventDefault();void saveTurnPriority(false)};
$('priority-auto').onclick=()=>void saveTurnPriority(true);

// References live in processing details, not inside customer-facing prose.
const originalQuality=showQuality;
showQuality=function(view,extra=''){
  originalQuality(view,extra);renderImageEvidence();
  const turn=triageTurn(view);
  const plan=turn&&turn===triageTurn(selected)?view.support_plan:null;
  const scores=[];
  if(['E1','E2','E3'].includes(plan?.current_emotion))scores.push('本轮情绪 '+plan.current_emotion);
  if(!isUnified()&&Number.isInteger(plan?.priority)&&plan.priority>=1&&plan.priority<=5)scores.push('优先级 '+plan.priority+'/5');
  if(scores.length){
    const line=document.createElement('p');line.id='draft-triage';line.className='feature-info';
    line.dataset.turn=turn;line.textContent=scores.join(' · ');$('draft-info').appendChild(line);
  }
  const refs=view.knowledge_references||[];
  const statuses={empty:'尚无启用的产品资料',model_unknown:'未识别到具体型号',no_relevant_fact:'资料中未找到直接相关的参数',unavailable:'产品资料暂不可用'};
  const node=document.createElement('section');node.id='knowledge-references';
  node.innerHTML='<h3>产品资料参考</h3>'+(view.knowledge_requires_version?'<p class="knowledge-warning">同一系列存在不同硬件版本，需核对型号代码，不能混用参数。</p>':'')+
    (refs.length?'<p class="feature-info">以下资料用于本次起草，供人工核对；空白或 / 表示未确认，Android 不表示允许安装 APK。价格、库存和订单状态须查询实时来源。</p>'+refs.map(r=>'<details class="knowledge-reference"><summary>'+esc(r.product)+' · '+esc(r.label)+'</summary><pre>'+esc(r.value)+'</pre><a href="/review/product-knowledge/sources/'+encodeURIComponent(r.source_id)+'/file" download>'+esc(r.source)+' · '+esc(r.location)+' · v'+esc(r.version)+' · 下载原文件</a></details>').join(''):
      '<p class="feature-info">'+esc(statuses[view.knowledge_status]||'未记录产品资料参考')+'，不能据此猜测功能。</p>');
  $('draft-info').appendChild(node);
  const prepared=view.erp_evidence;
  if(prepared){
    const evidence=document.createElement('section');evidence.id='draft-erp-evidence';
    const orders=(prepared.orders||[]).filter(o=>['confirmed','manual_confirmed'].includes(o.match_status));
    evidence.innerHTML='<h3>起草时的领星资料</h3><p class="feature-info">'+esc(erpStatusNames[prepared.status]||'当时关联状态待核对')+(prepared.updated_at?' · '+esc(erpTime(prepared.updated_at)):'')+' · '+orders.length+' 个已关联订单</p>'+
      '<p class="feature-info">这是本次起草保留的资料快照；当前客户资料更新后，已有草稿不会自行改写。退款、换机等仍由人工决定。</p>'+
      orders.map(o=>'<details class="knowledge-reference"><summary>'+esc(o.order_number)+' · '+esc(o.platform||'')+'</summary><p>'+esc((o.items||[]).map(i=>i.product_mapping?.model||i.title||i.product_name||i.sku||'待核对产品').join('、'))+'</p><p>机器 SN：'+esc((o.serial_numbers||[]).map(simpleText).filter(Boolean).join('、')||snStatusNames[o.sn_status]||'未取得')+'</p></details>').join('');
    $('draft-info').appendChild(evidence);
  }
};

let knowledgeSources=[],knowledgeSource=null,knowledgeNext=null,knowledgeFact=null,knowledgeLoading=false,knowledgeRequest=0;
async function loadKnowledgeSources(){
  knowledgeSources=(await api('/review/product-knowledge/sources')).sources;
  $('knowledge-sources').innerHTML=knowledgeSources.map(s=>'<button class="knowledge-source '+(knowledgeSource?.id===s.id?'selected':'')+'" data-knowledge-source="'+esc(s.id)+'"><strong>'+esc(s.filename)+'</strong><small>v'+esc(s.version)+' · '+(s.active?'已启用':'未启用')+' · '+s.metadata.fact_count+' 条参数</small></button>').join('')||'<p class="feature-info">上传资料后检查参数，再确认启用。</p>';
  document.querySelectorAll('[data-knowledge-source]').forEach(b=>b.onclick=()=>selectKnowledge(b.dataset.knowledgeSource));
}
async function selectKnowledge(id){
  knowledgeSource=knowledgeSources.find(s=>s.id===id);if(!knowledgeSource)return;
  knowledgeFact=null;knowledgeNext=null;++knowledgeRequest;
  document.querySelectorAll('[data-knowledge-source]').forEach(b=>b.classList.toggle('selected',b.dataset.knowledgeSource===id));
  $('knowledge-source-title').textContent=knowledgeSource.filename+' · v'+knowledgeSource.version;
  $('knowledge-original').href=mailboxUrl('/review/product-knowledge/sources/'+encodeURIComponent(id)+'/file');$('knowledge-original').classList.remove('hidden');
  $('knowledge-activate').textContent=knowledgeSource.active?'停用此资料':'确认启用资料';$('knowledge-activate').classList.remove('hidden');
  const meta=knowledgeSource.metadata||{};
  $('knowledge-warnings').innerHTML='<p>待核对 '+(meta.review_count||0)+' 项 · 未确认 '+(meta.unknown_count||0)+' 项'+(meta.image_count?' · 含 '+meta.image_count+' 张嵌入图片；图片识别结果须以导入警告为准，不能视为已读参数':'')+'</p>'+(meta.warnings||[]).map(w=>'<p>'+esc(w.location)+'：'+esc(w.reason)+'</p>').join('');
  $('knowledge-query').value='';await loadKnowledgeFacts(0);
}
async function loadKnowledgeFacts(offset=0){
  if(!knowledgeSource)return;
  const source=knowledgeSource,request=++knowledgeRequest;
  $('knowledge-facts').textContent='正在读取参数…';$('knowledge-more').classList.add('hidden');$('knowledge-error').textContent='';
  const value=await api('/review/product-knowledge/sources/'+encodeURIComponent(source.id)+'/facts?offset='+offset+'&q='+encodeURIComponent($('knowledge-query').value));
  if(request!==knowledgeRequest||knowledgeSource?.id!==source.id)return;
  knowledgeNext=value.next_offset;
  $('knowledge-facts').innerHTML='<p class="feature-info">共 '+value.total+' 条 · 按完整型号 / 硬件代码核对，勿合并不同版本</p>'+value.records.map(r=>'<article class="knowledge-fact"><strong>'+esc(r.model_name)+' · '+esc(r.label)+'</strong><pre>'+esc(r.value)+'</pre><small>'+esc(r.category)+' · '+esc(r.location)+'</small>'+(r.original_value!==undefined&&r.original_value!==r.value?'<details class="knowledge-original-value"><summary>原始参数值</summary><pre>'+esc(r.original_value)+'</pre></details>':'')+'<span class="knowledge-badge '+(r.status==='review'?'review':'')+'">'+({ready:'可用于起草',unknown:'来源未确认',review:'待核对，不用于起草'}[r.status])+(r.reason?' · '+esc(r.reason):'')+'</span> <button class="button subtle" data-knowledge-fact="'+esc(r.id)+'">修改</button></article>').join('');
  $('knowledge-more').classList.toggle('hidden',knowledgeNext===null);
  document.querySelectorAll('[data-knowledge-fact]').forEach(b=>b.onclick=()=>{
    knowledgeFact=value.records.find(r=>r.id===b.dataset.knowledgeFact);$('knowledge-edit-label').textContent=knowledgeFact.model_name+' · '+knowledgeFact.label+' · '+knowledgeFact.location;
    $('knowledge-edit-value').value=knowledgeFact.value;$('knowledge-edit-status').value=knowledgeFact.status;$('knowledge-edit-error').textContent='';$('knowledge-edit-dialog').showModal();
  });
}
$('settings-knowledge').onclick=async()=>{
  if(status.user?.role!=='admin')return;
  $('knowledge-error').textContent='';$('knowledge-dialog').showModal();
  try{await loadKnowledgeSources();if(knowledgeSources.length)await selectKnowledge(knowledgeSources.find(s=>s.active)?.id||knowledgeSources[0].id)}catch(e){$('knowledge-error').textContent=e.message}
};
$('knowledge-close').onclick=()=>{++knowledgeRequest;$('knowledge-dialog').close()};
$('knowledge-search').onclick=()=>loadKnowledgeFacts(0).catch(e=>$('knowledge-error').textContent=e.message);
$('knowledge-query').onkeydown=e=>{if(e.key==='Enter')$('knowledge-search').onclick()};
$('knowledge-more').onclick=()=>loadKnowledgeFacts(knowledgeNext).catch(e=>$('knowledge-error').textContent=e.message);
$('knowledge-refresh').onclick=async()=>{try{const id=knowledgeSource?.id;await loadKnowledgeSources();if(id)await selectKnowledge(id)}catch(e){$('knowledge-error').textContent=e.message}};
$('knowledge-activate').onclick=async()=>{
  if(status.user?.role!=='admin'||!knowledgeSource||knowledgeLoading)return;knowledgeLoading=true;$('knowledge-activate').disabled=true;
  try{const value=await api('/review/product-knowledge/sources/'+encodeURIComponent(knowledgeSource.id)+'/active','PUT',{revision:knowledgeSource.revision,enabled:!knowledgeSource.active});await loadKnowledgeSources();await selectKnowledge(value.id);notify(value.active?'已启用；后续起草会检索该版本资料':'资料已停用，后续起草不再参考')}
  catch(e){$('knowledge-error').textContent=e.message}finally{knowledgeLoading=false;$('knowledge-activate').disabled=false}
};
$('knowledge-edit-close').onclick=()=>$('knowledge-edit-dialog').close();
$('knowledge-edit-save').onclick=async()=>{
  if(status.user?.role!=='admin'||!knowledgeSource||!knowledgeFact)return;$('knowledge-edit-save').disabled=true;
  try{knowledgeSource=await api('/review/product-knowledge/sources/'+encodeURIComponent(knowledgeSource.id)+'/facts/'+encodeURIComponent(knowledgeFact.id),'PUT',{
    revision:knowledgeSource.revision,value:$('knowledge-edit-value').value,status:$('knowledge-edit-status').value});$('knowledge-edit-dialog').close();await loadKnowledgeFacts(0);notify('参数已更新，后续起草使用新内容')}
  catch(e){$('knowledge-edit-error').textContent=e.message}finally{$('knowledge-edit-save').disabled=false}
};
$('knowledge-upload').onclick=()=>{if(status.user?.role==='admin')$('knowledge-file').click()};
$('knowledge-file').onchange=async()=>{
  const file=$('knowledge-file').files[0];if(status.user?.role!=='admin'||!file||knowledgeLoading)return;
  if(file.size>20*1048576)return notify('资料每份最多 20 MB');
  knowledgeLoading=true;$('knowledge-upload').disabled=true;$('knowledge-upload-status').textContent='正在上传并解析资料…';
  try{const value=await new Promise((resolve,reject)=>{
    const xhr=new XMLHttpRequest();xhr.open('POST','/review/product-knowledge/upload?filename='+encodeURIComponent(file.name)+'&product='+encodeURIComponent($('knowledge-product').value));xhr.withCredentials=true;xhr.timeout=600000;
    for(const [k,v] of Object.entries(mailboxHeaders()))xhr.setRequestHeader(k,v);
    xhr.setRequestHeader('Content-Type','application/octet-stream');xhr.upload.onprogress=e=>{$('knowledge-upload-status').textContent=e.lengthComputable&&e.loaded<e.total?'正在上传 '+Math.round(e.loaded/e.total*100)+'%':'正在完整读取资料，请稍候…'};
    xhr.onerror=()=>reject(Error('连接失败，请检查网络'));
    xhr.ontimeout=()=>reject(Error('解析等待超时，可稍后刷新资料列表；资料不会自动启用。'));
    xhr.onload=()=>{try{const data=JSON.parse(xhr.responseText);xhr.status>=200&&xhr.status<300?resolve(data):reject(Error(data.detail||'资料上传失败'))}catch{reject(Error('服务器未返回有效结果'))}};xhr.send(file);
  });await loadKnowledgeSources();await selectKnowledge(value.id);$('knowledge-upload-status').textContent='资料已读取，请检查参数后启用';
  }catch(e){$('knowledge-error').textContent=e.message;$('knowledge-upload-status').textContent='上传未完成，可刷新查看结果'}finally{knowledgeLoading=false;$('knowledge-upload').disabled=false;$('knowledge-file').value=''}
};
}
