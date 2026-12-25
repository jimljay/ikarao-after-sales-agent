"""Read-only, opt-in company SN lookup. Nothing here writes a profile or a draft."""
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import date, datetime

import httpx
from fastapi import HTTPException

from app import mailboxes, lookup_service_auth, sn_device

# These endpoints were observed independently on each site's normal device search.
PRODUCTION_URL='https://admin-api.ikarao.com/sysDevice/list'
DEMO_URL='https://admin-api-test.ikarao.com/sysDevice/list'
# Only isolated fixtures may inject a Demo provider. Deployed code leaves it unset.
activation_provider=None
NEGATIVE_RECHECK_SECONDS=24*60*60
FAILURE_RECHECK_SECONDS=6*60*60
DENIED_RECHECK_SECONDS=15*60


def credential_name(environment):
    return 'COMPANY_SN_PRODUCTION_AUTHORIZATION' if environment=='production' else 'COMPANY_SN_LOOKUP_TOKEN'


def trusted_target(cfg):
    return (cfg.get('environment'),cfg.get('url')) in (('production',PRODUCTION_URL),('test',DEMO_URL))


def result(status, reason='', **fields):
    return {'status':status,'first_activated_at':None,**({'reason':reason} if reason else {}),**fields}


def configuration():
    raw = os.getenv('COMPANY_SN_LOOKUP_CONFIG', '').strip()
    if not raw:
        return None
    cfg = json.loads(raw)
    if not isinstance(cfg, dict):
        raise ValueError('config')
    if not trusted_target(cfg):
        raise ValueError('unverified environment or endpoint')
    if not isinstance(cfg.get('mailbox_ids'),list) or not all(isinstance(v,str) and v for v in cfg['mailbox_ids']) or not cfg['mailbox_ids']:
        raise ValueError('scope')
    if ('success_field' in cfg)!=('success_value' in cfg) or ('success_field' in cfg and not isinstance(cfg['success_field'],str)):
        raise ValueError('business status')
    return cfg


def registry_key(serial):
    # Only this official encoding has verified case-insensitive semantics.
    if re.fullmatch(sn_device.PREFIX + r'[A-Z][0-9]{4,46}', serial, re.I | re.ASCII):
        return serial.lower()
    return serial


def extract(payload, serial, *, official=False):
    """Use only the exact device code and actAt. Upstream rows may contain private data."""
    data=payload['data']
    total=data['total']
    if isinstance(total,str) and re.fullmatch(r'[0-9]{1,12}',total):
        total=int(total)
    rows=data['records']
    if type(total) is not int or total<0 or not isinstance(rows,list) or total<len(rows):
        return result('error','unexpected_response')
    # The official list can return a registered family code with a different
    # letter case. Match the entire encoded SN, including every suffix digit.
    key=registry_key(serial) if official else serial
    exact=[]
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get('sn'),str) or not row['sn']:
            return result('error','unexpected_response')
        registered = row['sn']
        if (registry_key(registered) if official else registered)==key:
            exact.append(row)
    if len(exact)>1:return result('conflict','multiple_matches')
    if total!=len(rows):return result('error','incomplete_response')
    if not exact:return result('not_found')
    stamp=exact[0].get('actAt')
    if stamp is None or stamp=='':return result('found','missing_activation_time')
    if not valid_time(stamp):
        return result('error','unexpected_response')
    return result('found',first_activated_at=stamp)


def valid_time(stamp):
    if not isinstance(stamp,str):return False
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}',stamp):
            date.fromisoformat(stamp)
        elif re.fullmatch(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:?\d{2})?',stamp):
            datetime.fromisoformat(stamp)
        else:return False
        return True
    except ValueError:return False


def queryable_serial(serial):
    from app.sn_device import BARE_SERIAL, TOKEN

    if not isinstance(serial, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9-]{3,63}', serial):
        return False
    # The product parser already distinguishes known family hints from complete serials.
    # Keep confirmed legacy identifiers outside these families eligible.
    return not TOKEN.match(serial) or bool(BARE_SERIAL.fullmatch(serial))


def fetch(cfg, serial, *, transport=None, deadline=None):
    if deadline is None:
        deadline=time.monotonic()+10.0
    if not trusted_target(cfg):return result('unconfigured','invalid_configuration')
    production=cfg['environment']=='production'
    if not production and not isinstance(transport,httpx.MockTransport):
        return result('unconfigured','demo_offline_only')
    if not queryable_serial(serial):
        return result('unavailable','no_confirmed_serial')
    secret=os.getenv(credential_name(cfg['environment']))
    if not secret:
        if not production or not lookup_service_auth.account('COMPANY_SN_PRODUCTION'):
            return result('unconfigured','missing_service_authorization')
        origin=PRODUCTION_URL.rsplit('/sysDevice/list',1)[0]
        try:
            with httpx.Client(trust_env=False, timeout=3, follow_redirects=False) as client:
                lookup_service_auth.attach_deadline(client, deadline + 1.0, transport=transport)
                for attempt in range(2):
                    with lookup_service_auth.service_headers(client,origin,system='ikarao',deadline=deadline) as auth:
                        value=fetch_authorized(cfg,serial,auth['Authorization'],transport,
                                               detect_expiry=attempt==0,deadline=deadline)
                    if value.get('reason')!='session_expired':
                        return value
                    client.cookies.clear()
        except lookup_service_auth.LoginError as exc:return result('error',str(exc))
        except httpx.TimeoutException:return result('error','timeout')
        except (httpx.HTTPError,ValueError,TypeError,AttributeError):return result('error','authentication_unavailable')
    return fetch_authorized(cfg,serial,secret,transport,deadline=deadline)


def retry_after_delay(header):
    from email.utils import parsedate_to_datetime
    from datetime import timezone

    if not header:
        return 0
    try:
        if header.isascii() and header.isdecimal() and len(header)<=12:
            return int(header)
        at=parsedate_to_datetime(header)
        return max(0,at.replace(tzinfo=at.tzinfo or timezone.utc).timestamp()-time.time())
    except (TypeError,ValueError,OverflowError,AttributeError):
        return 0


def fetch_authorized(cfg,serial,secret,transport,*,detect_expiry=False,deadline=None):
    if deadline is None:
        deadline=time.monotonic()+3.0
    remaining=deadline-time.monotonic()
    if remaining<=0:return result('error','timeout')
    headers={'Authorization':secret,'Accept-Encoding':'identity','Content-Type':'application/json;charset=UTF-8'}
    body={'sn':serial,'current':1,'size':2,
          'email':'','countryFilter':'','model':'','actStartDate':'','actEndDate':''}
    try:
        # No browser session, redirects, ambient proxy or HTTP client access log.
        request=httpx.Request('POST',cfg['url'],json=body,headers=headers,
                              extensions={'timeout':httpx.Timeout(max(0.1,min(2.0,remaining))).as_dict()})
        with (transport if transport is not None else lookup_service_auth.deadline_transport(deadline)) as connection:
            response=connection.handle_request(request)
            try:
                if time.monotonic()>deadline:return result('error','timeout')
                if detect_expiry and response.status_code==401:return result('error','session_expired')
                if response.status_code in (401,403):return result('error','permission_denied')
                if response.status_code==429:
                    return result('error','rate_limited',retry_after_seconds=retry_after_delay(response.headers.get('Retry-After')))
                if response.status_code!=200:return result('error','upstream_error')
                if response.headers.get('content-encoding','identity').lower()!='identity':
                    return result('error','unexpected_response')
                data=bytearray()
                chunks=response.iter_raw() if not response.is_stream_consumed else [response.content]
                for chunk in chunks:
                    if time.monotonic()>deadline:return result('error','timeout')
                    if len(data)+len(chunk)>65536:return result('error','oversized_response')
                    data.extend(chunk)
                payload=json.loads(data)
                if not isinstance(payload,dict) or payload.get('success') is False:return result('error','upstream_error')
                if cfg['environment']=='production' and 'code' in payload and payload['code']!=200:
                    if detect_expiry and payload['code']==401:return result('error','session_expired')
                    return result('error','permission_denied' if payload['code'] in (401,403) else 'upstream_error')
                if 'success_field' in cfg and payload.get(cfg['success_field'])!=cfg['success_value']:
                    return result('error','upstream_error')
                return extract(payload,serial,official=cfg['environment']=='production')
            finally:
                response.close()
    except httpx.TimeoutException:return result('error','timeout')
    except httpx.HTTPError:return result('error','unavailable')
    except (KeyError,TypeError,AttributeError,ValueError,RecursionError):return result('error','unexpected_response')


def confirmed(store, view, email, *, require_archived=False, stored_only=False, expected_state=''):
    """Re-read scoped stored evidence on completion, including concurrent manual changes."""
    from app.customer_history import identity
    from app.customer_inquiry import product_summary, read
    from app.document_reading import ENGINE
    from app.mail_sync import store as mail_store
    tid=view['thread_id']
    archive=mail_store()
    current=archive.get(tid,include_state=True) if expected_state else archive.get(tid)
    if expected_state:
        from app.stored_mail import revision
        if not current or current.get('reply_state')!=expected_state or revision(current)!=revision(view):
            return '', '', 'changed'
    if current is None:
        if require_archived:return '', '', 'changed'
        current=view
    if identity(current,store.mailbox)!=email:return '', '', 'changed'
    inquiry=read(store,tid,email,stored_only=stored_only)
    mid=inquiry.get('latest_message_id','')
    from app.customer_profiles import scoped_view
    turns=scoped_view(current,email,store.mailbox)['turns']
    if not turns:return '', '', 'changed'
    latest=turns[-1].get('id')
    request_turns=scoped_view(view,email,store.mailbox)['turns']
    if not latest or not request_turns or request_turns[-1].get('id')!=latest:return '', '', 'changed'
    rows=archive.message_readings(tid,ENGINE)
    current={**current,'attachment_readings':rows or view.get('attachment_readings',[])}
    if not stored_only and mid!=latest and any(
            row.get('message_id')==latest and any(f.get('field')=='serial_number' for f in
                (row.get('image_evidence') or {}).get('candidates',[])) for row in rows):
        # A late OCR completion may precede the first profile GET. Use the current mirror only.
        from app.customer_inquiry import ensure
        inquiry=ensure(store,current,email)
        mid=inquiry.get('latest_message_id','')
    if mid!=latest:return '', '', 'changed'
    profile=store.customer(email)
    summary,ambiguous,sources=product_summary(current,email,inquiry,profile,store.mailbox,True)
    if not summary.get('serial_number') and 'serial_number' not in ambiguous:
        from app import stored_mail
        if stored_mail.enabled():
            from app.erp_compact_profile import applied
            applied(store,current,email,inquiry,profile,summary,ambiguous,sources)
    serial=summary.get('serial_number','')
    origin=sources.get('serial_number',{})
    manual=origin.get('method')=='manual'
    if 'serial_number' in ambiguous or (inquiry.get('sn_conflict') and not manual):return mid,'','serial_conflict'
    if not queryable_serial(serial):
        return mid,'','no_confirmed_serial'
    if origin.get('method') not in {'manual','customer_subject','customer_mail','attachment_ocr','forwarded_receipt','attachment_format','lingxing_readonly','corroborated_prior_serial'}:
        return mid,'','no_confirmed_serial'
    if origin['method']=='attachment_ocr' and origin.get('reading_reliability') not in {'text','high_confidence_ocr'}:
        return mid,'','no_confirmed_serial'
    return mid,serial,''


def activation_snapshot(db,key):
    table=db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='company_activation_snapshot'").fetchone()
    row=db.execute('SELECT payload FROM company_activation_snapshot WHERE key=?',(key,)).fetchone() if table else None
    return json.loads(row[0]) if row else None


def activation_attempt(db,key):
    table=db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='company_activation_attempt'").fetchone()
    row=db.execute('SELECT checked_at,error FROM company_activation_attempt WHERE key=?',(key,)).fetchone() if table else None
    return (row[0],json.loads(row[1]) if row[1] else None) if row else (0,None)


def activation_recheck_due(saved,checked_at,failure,now,refresh_negative):
    if saved and saved['status']=='found' and saved.get('first_activated_at'):
        return False
    if saved and saved.get('reason')=='permission_denied':
        return checked_at+DENIED_RECHECK_SECONDS<=now
    if failure and not saved:
        return checked_at+FAILURE_RECHECK_SECONDS<=now
    if not saved:
        return True
    return (refresh_negative and (saved['status']=='not_found' or saved.get('reason')=='missing_activation_time')
            and checked_at+(FAILURE_RECHECK_SECONDS if failure else NEGATIVE_RECHECK_SECONDS)<=now)


def definitive_activation(value):
    return value['status'] in {'found','not_found','conflict'} or value.get('reason')=='permission_denied'


def save_activation_snapshot(db,key,writer,payload):
    db.execute('''CREATE TABLE IF NOT EXISTS company_activation_snapshot
                  (key TEXT PRIMARY KEY, writer TEXT NOT NULL, payload TEXT NOT NULL)''')
    db.execute('INSERT OR REPLACE INTO company_activation_snapshot VALUES (?,?,?)',(key,writer,payload))


def save_activation_attempt(db,key,writer,value):
    db.execute('''CREATE TABLE IF NOT EXISTS company_activation_attempt
                  (key TEXT PRIMARY KEY, writer TEXT NOT NULL, checked_at REAL NOT NULL, error TEXT)''')
    error=json.dumps(value) if value['status']=='error' and not definitive_activation(value) else None
    db.execute('INSERT OR REPLACE INTO company_activation_attempt VALUES (?,?,?,?)',(key,writer,time.time(),error))


def activation_cohort_managed(db,key):
    table=db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='company_activation_cohort_guard'").fetchone()
    return bool(table and db.execute('SELECT 1 FROM company_activation_cohort_guard WHERE key=?',(key,)).fetchone())


def claim(store, key, *, save_activation=False, recovery=False, refresh_negative=True, manual=False):
    """Atomic, bounded claim shared by workbench processes; crashed owners expire."""
    now=time.time()
    with store.db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS company_serial_cache (key TEXT PRIMARY KEY, token TEXT, until REAL, payload TEXT)')
        db.execute('BEGIN IMMEDIATE')
        if save_activation and not manual and activation_cohort_managed(db,key):
            saved=activation_snapshot(db,key)
            _,failure=activation_attempt(db,key)
            return '', saved or failure or result('unavailable','batch_in_progress')
        if manual:
            saved=activation_snapshot(db,key)
            if saved and saved.get('status')=='found' and valid_time(saved.get('first_activated_at')):
                return '',saved
        if recovery:
            snapshot=activation_snapshot(db,key)
            checked_at,failure=activation_attempt(db,key)
            # An already queued job may retry a transient failure under the
            # queue's budget. The scanner supplies the longer cool-down for
            # creating a new job after the first one has finished.
            retry_negative=(failure and refresh_negative and snapshot
                            and (snapshot['status']=='not_found' or snapshot.get('reason')=='missing_activation_time'))
            if snapshot and not retry_negative and not activation_recheck_due(snapshot,checked_at,failure,now,refresh_negative):
                return '',snapshot
        old=db.execute('SELECT until,payload FROM company_serial_cache WHERE key=?',(key,)).fetchone()
        if recovery and not snapshot and old and old[1]:
            previous=json.loads(old[1])
            if previous.get('status')=='found' and valid_time(previous.get('first_activated_at')):
                # Even an expired, still-present positive is bound to this
                # exact authorized inquiry. Preserve it without a second call.
                writer=uuid.uuid4().hex
                save_activation_snapshot(db,key,writer,old[1])
                save_activation_attempt(db,key,writer,previous)
                return '',previous
        if manual and old and old[1]:
            previous=json.loads(old[1])
            if previous.get('status')=='found' and valid_time(previous.get('first_activated_at')):
                save_activation_snapshot(db,key,uuid.uuid4().hex,old[1])
                return '',previous
        if old and old[0]>now and (not manual or not old[1]):
            value=json.loads(old[1]) if old[1] else result('pending')
            if save_activation and definitive_activation(value) and not activation_snapshot(db,key):
                writer=uuid.uuid4().hex
                save_activation_snapshot(db,key,writer,old[1])
                save_activation_attempt(db,key,writer,value)
            return '',value
        db.execute('DELETE FROM company_serial_cache WHERE rowid IN (SELECT rowid FROM company_serial_cache WHERE until<=? LIMIT 64)',(now,))
        if db.execute("SELECT COUNT(*) FROM company_serial_cache WHERE token!='' AND until>?",(now,)).fetchone()[0]>=4:
            return '',result('pending','busy')
        owner=uuid.uuid4().hex
        db.execute('INSERT OR REPLACE INTO company_serial_cache VALUES (?,?,?,NULL)',(key,owner,now+15))
        return owner,None


def activation_access():
    try:cfg=configuration()
    except (KeyError,TypeError,ValueError):return result('unconfigured','invalid_configuration')
    if not cfg:return result('unconfigured')
    provider=fetch if cfg['environment']=='production' else activation_provider
    if provider is None:return result('unconfigured','demo_offline_only')
    authorization=os.getenv(credential_name(cfg['environment']))
    if cfg['environment']=='production':
        authorization=lookup_service_auth.cache_identity(authorization,'COMPANY_SN_PRODUCTION')
    if not authorization:return result('unconfigured','missing_service_authorization')
    return cfg,provider,authorization


def recovery_available(mailbox_id):
    access=activation_access()
    return isinstance(access,tuple) and mailbox_id in access[0]['mailbox_ids']


def lookup(store,view,email,require_archived=None, *, stored_only=False, archived_worker=False, recovery=False):
    from app import activation_pending, stored_mail

    access=activation_access()
    if isinstance(access,dict):
        return access
    cfg,provider,authorization=access
    if not stored_only and activation_pending.enabled():
        from app.mail_sync import store as mail_store
        activation_pending.schedule(mail_store(),store,view,email)
        if archived_worker:
            return result('unavailable','batch_in_progress')
        stored_only=True
    value=scoped_lookup(store,view,email,cfg,authorization,'activation-only-scoped-v4',provider,result,
                        require_archived=require_archived,stored_only=stored_only,archived_worker=archived_worker,
                        save_activation=stored_only or archived_worker or stored_mail.enabled(),recovery=recovery)
    if (stored_only and not recovery and not archived_worker and value.get('reason')=='no_confirmed_serial'):
        restored=read_displaced_subject_snapshot(store,view,email,cfg,authorization)
        if restored:
            return restored
    return value


def binding_key(namespace, credential_scope, cfg, mailbox_id, mailbox, thread, email, mid, serial):
    data=[namespace,credential_scope,cfg,mailbox_id,mailbox,thread,email,mid,serial]
    return hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()


def read_displaced_subject_snapshot(store,view,email,cfg,authorization):
    # Read only a positive snapshot previously created for this exact inquiry.
    from app.customer_history import identity
    from app.customer_inquiry import read
    from app.customer_profiles import scoped_view
    from app.document_reading import ENGINE
    from app.mail_sync import store as mail_store
    from app.serial_continuity import subject_values
    from app.stored_mail import revision

    binding=mailboxes.current.get()
    if not binding or not binding.actor_id or binding.box['id'] not in cfg['mailbox_ids']:
        return None
    archive=mail_store()
    if archive.mailbox!=store.mailbox or binding.box['email'].casefold()!=store.mailbox:
        return None
    thread=view['thread_id']
    credential_scope=hashlib.sha256(authorization.encode()).hexdigest()

    def state():
        mailboxes.recheck()
        mirror=archive.get(thread,include_state=True)
        if not mirror or identity(mirror,store.mailbox)!=email or revision(mirror)!=revision(view):
            return None
        mid=mirror.get('latest_customer_message_id')
        inquiry=read(store,thread,email,stored_only=True)
        if not mid or inquiry.get('latest_message_id')!=mid:
            return None
        profile=store.customer(email)
        scoped=scoped_view(mirror,email,store.mailbox)['turns']
        if not scoped or scoped[-1].get('id')!=mid:
            return None
        mirror={**mirror,'attachment_readings':archive.message_readings(thread,ENGINE)}
        values=subject_values(mirror,scoped,inquiry,profile,store.mailbox,email)
        return (mid,mirror.get('reply_state'),inquiry['revision'],profile['revision'],values) if values else None

    try:
        before=state()
        if not before:
            return None
        mid,_,_,_,values=before
        with store.db() as db:
            for serial in values:
                key=binding_key('activation-only-scoped-v4',credential_scope,cfg,binding.box['id'],store.mailbox,
                                thread,email,mid,serial)
                loaded=activation_snapshot(db,key)
                if loaded and loaded.get('status')=='found' and valid_time(loaded.get('first_activated_at')):
                    break
            else:
                return None
        if state()!=before:
            return None
        return result('found',first_activated_at=loaded['first_activated_at'],message_id=mid,
                      serial_number=serial,environment=cfg['environment'],restored_subject_snapshot=True)
    except sqlite3.Error:
        return None


def opening_lookup(store,view,email, *, claim_provider):
    access=activation_access()
    if isinstance(access,dict):
        return access
    cfg,provider,authorization=access
    return scoped_lookup(store,view,email,cfg,authorization,'activation-only-scoped-v4',provider,result,
                         require_archived=True,save_activation=True,manual=True,claim_provider=claim_provider)


def scoped_lookup(store,view,email,cfg,authorization,namespace,provider,status_result,require_archived=None, *,
                  project_result=None,stored_only=False,archived_worker=False,save_activation=False,recovery=False,manual=False,claim_provider=None):
    """Cache a narrow projection only for the current authorized device and message."""
    from app.mail_sync import store as mail_store
    bound=mailboxes.current.get()
    if (not bound or bound.box['email'].casefold()!=store.mailbox or bound.box['id'] not in cfg['mailbox_ids']
            or (not bound.actor_id and not (archived_worker and require_archived is True))):
        return status_result('unavailable','mailbox_not_enabled')
    mailboxes.recheck()
    try:
        if require_archived is None:
            require_archived=stored_only or mail_store().get(view['thread_id']) is not None
        confirmation_options={'require_archived':require_archived}
        if stored_only or recovery or manual:
            confirmation_options['stored_only']=True
        if manual:
            confirmation_options['expected_state']='pending'
        elif recovery:
            confirmation_options['expected_state']=view.get('reply_state') or 'pending'
        mid,serial,reason=confirmed(store,view,email,**confirmation_options)
        if reason:return status_result('conflict' if reason=='serial_conflict' else 'unavailable',reason)
        credential_scope=hashlib.sha256(authorization.encode()).hexdigest()
        key=binding_key(namespace,credential_scope,cfg,bound.box['id'],store.mailbox,view['thread_id'],email,mid,serial)
        if stored_only:
            with store.db() as db:
                saved=activation_snapshot(db,key) if save_activation else None
                checked_at,failure=activation_attempt(db,key) if save_activation else (0,None)
                if recovery:
                    return {**(saved or failure or status_result('pending','not_saved')),
                            'recheck_due':not activation_cohort_managed(db,key)
                            and activation_recheck_due(saved,checked_at,failure,time.time(),True)}
                short_cache=db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='company_serial_cache'").fetchone()
                row=None
                if not saved and not failure and short_cache:
                    row=db.execute('SELECT payload FROM company_serial_cache WHERE key=?',(key,)).fetchone()
            value=saved or failure or (json.loads(row[0]) if row and row[0] else None)
            if not value:
                return status_result('pending','not_saved')
            owner=''
        else:
            persist_scope=save_activation and require_archived
            owner,value=claim(store,key,save_activation=True,recovery=recovery,manual=manual) if persist_scope else claim(store,key)
        if not owner and value.get('status')=='pending':
            return status_result('pending',value.get('reason',''))
        if owner:
            try:
                mailboxes.recheck()
                if manual:
                    def query():
                        mailboxes.recheck()
                        if confirmed(store,view,email,**confirmation_options)!=(mid,serial,''):
                            return status_result('unavailable','changed')
                        return provider(cfg,serial)
                    value=claim_provider(query)
                else:
                    value=provider(cfg,serial)
                mailboxes.recheck()
                unchanged=confirmed(store,view,email,**confirmation_options)==(mid,serial,'')
            except (HTTPException, sqlite3.Error):
                with store.db() as db:db.execute('DELETE FROM company_serial_cache WHERE key=? AND token=?',(key,owner))
                raise
            if not unchanged:
                with store.db() as db:db.execute('DELETE FROM company_serial_cache WHERE key=? AND token=?',(key,owner))
                return status_result('unavailable','changed')
            if manual and value.get('status')=='pending':
                with store.db() as db:
                    db.execute('DELETE FROM company_serial_cache WHERE key=? AND token=?',(key,owner))
                return status_result('pending',value.get('reason',''))
            ttl={'found':900,'not_found':120,'conflict':120}.get(value['status'],30)
            expires=time.time()+ttl
            # A definitive result belongs to the archived inquiry. The shared
            # short-lived cache only governs retries and in-flight lookups.
            persist=persist_scope and definitive_activation(value)
            record_attempt=persist or (persist_scope and value['status']=='error')
            with store.db() as db:
                if project_result:
                    db.execute('BEGIN IMMEDIATE')
                    if not db.execute('SELECT 1 FROM company_serial_cache WHERE key=? AND token=?',(key,owner)).fetchone():
                        return status_result('pending','superseded')
                    value=project_result(db,key,value)
                payload=json.dumps(value)
                change=db.execute("UPDATE company_serial_cache SET token='',until=?,payload=? WHERE key=? AND token=?",
                                  (expires,payload,key,owner))
                if not change.rowcount:return status_result('pending','superseded')
                if persist:
                    save_activation_snapshot(db,key,owner,payload)
                if record_attempt:
                    save_activation_attempt(db,key,owner,value)
        mailboxes.recheck()
        if confirmed(store,view,email,**confirmation_options)!=(mid,serial,''):
            if owner:
                # Never remove a newer claim for this key.
                with store.db() as db:
                    db.execute("DELETE FROM company_serial_cache WHERE key=? AND token='' AND until=?",(key,expires))
                    if persist:
                        db.execute('DELETE FROM company_activation_snapshot WHERE key=? AND writer=?',(key,owner))
                    if record_attempt:
                        db.execute('DELETE FROM company_activation_attempt WHERE key=? AND writer=?',(key,owner))
            return status_result('unavailable','changed')
        return {**value,'message_id':mid,'serial_number':serial,**({'environment':cfg['environment']} if 'environment' in cfg else {})}
    except sqlite3.Error:
        return status_result('error','storage_unavailable')

def after_reading(view):
    """Trigger only under an already authorized mailbox. Never attach results to the LLM context."""
    binding=mailboxes.current.get()
    if not binding:return
    from app.customer_history import identity
    from app.feature_routes import store as feature_store
    from app.mail_sync import store as mail_store
    s=feature_store()
    try:
        email=identity(view,s.mailbox)
        archive=mail_store()
        had_archive=archive.get(view['thread_id']) is not None
        if not binding.actor_id:
            from app import activation_recovery, stored_mail
            if had_archive and stored_mail.enabled():
                activation_recovery.enqueue_confirmed(archive,s,view['thread_id'])
            return
        if os.getenv('COMPANY_SN_LOOKUP_CONFIG'):
            res=lookup(s,view,email,require_archived=had_archive)
            if res.get('reason')=='changed':
                return
        if os.getenv('METABASE_SHIPMENT_CONFIG'):
            from app.shipment_channel import lookup as shipment_lookup
            shipment_lookup(s,view,email,require_archived=had_archive)
    except (HTTPException, sqlite3.Error):
        # Access or the local archive may have become unavailable during OCR.
        return
