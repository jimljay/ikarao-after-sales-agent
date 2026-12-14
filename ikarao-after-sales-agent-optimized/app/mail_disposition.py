"""Mailbox-scoped, reversible decisions on individual inbound messages."""
import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_dispositions(
  mailbox TEXT, thread_id TEXT, message_id TEXT, active INTEGER NOT NULL,
  revision INTEGER NOT NULL, actor TEXT NOT NULL, actor_id TEXT NOT NULL,
  updated_at REAL NOT NULL, summary TEXT NOT NULL, PRIMARY KEY(mailbox,thread_id,message_id));
CREATE INDEX IF NOT EXISTS disposition_inbox ON mail_dispositions(mailbox,active,updated_at DESC);
CREATE TABLE IF NOT EXISTS mail_disposition_events(
  mailbox TEXT,thread_id TEXT,message_id TEXT,revision INTEGER,action TEXT,
  actor TEXT,actor_id TEXT,updated_at REAL,PRIMARY KEY(mailbox,thread_id,message_id,revision));
"""


def current(db,mailbox,tid,mid):
    row=db.execute("""SELECT thread_id,message_id,active,revision,actor,actor_id,updated_at FROM mail_dispositions
                      WHERE mailbox=? AND thread_id=? AND message_id=?""",(mailbox,tid,mid)).fetchone()
    return {**dict(row),'active':bool(row['active'])} if row else None


def apply(summary,decision):
    if decision and decision['active'] and summary.get('reply_state')=='pending':
        return {**summary,'reply_state':'no_reply','disposition':decision}
    return summary


def set_status(archive,view,mid,active,user,expected=None):
    tid=view['thread_id'];box=archive.mailbox
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        from app.mailboxes import recheck
        recheck()
        old=current(db,box,tid,mid)
        stored=db.execute('SELECT summary FROM mail_threads WHERE mailbox=? AND id=?',(box,tid)).fetchone()
        summary=json.loads(stored[0]) if stored else {}
        if active and not stored:
            # A search result can be selected before its first mirror sync.
            # Write the decision now; the next normal sync projects the row.
            latest=view.get('selected_message') or (view.get('turns') or [{}])[-1]
            summary={'subject':view.get('subject',''),'sender':latest.get('sender') or latest.get('from',''),
                     'customer':latest.get('sender') or latest.get('from',''),'latest_customer_message_id':latest.get('id'),
                     'received_ms':latest.get('received_ms',0)}
        selected=summary.get('latest_customer_message_id') or (view.get('turns') or [{}])[-1].get('id')
        if active:
            from app.selected_inbound import require_pending
            require_pending({'latest_customer_message_id':selected,'reply_state':summary.get('reply_state','pending')},mid)
        if old and old['active']==active:
            return old
        rev=old['revision'] if old else 0
        if expected is not None and expected!=rev:
            raise ValueError('邮件处置已变化，请刷新后重新选择。')
        if not active and not old:
            raise ValueError('没有可撤销的不回复标记。')
        now=time.time()
        row_summary={**summary,'id':tid,'thread_id':tid,'latest_customer_message_id':mid,
                     'subject':summary.get('subject') or view.get('subject',''),
                     'reply_state':'no_reply'}
        row_summary.pop('disposition',None)
        if not active:
            original=db.execute('SELECT summary FROM mail_dispositions WHERE mailbox=? AND thread_id=? AND message_id=?',
                                (box,tid,mid)).fetchone()
            row_summary=json.loads(original[0])
        db.execute('INSERT OR REPLACE INTO mail_dispositions VALUES (?,?,?,?,?,?,?,?,?)',
                   (box,tid,mid,int(active),rev+1,user['name'],user['id'],now,json.dumps(row_summary,ensure_ascii=False)))
        db.execute('INSERT INTO mail_disposition_events VALUES (?,?,?,?,?,?,?,?)',
                   (box,tid,mid,rev+1,'no_reply' if active else 'undo',user['name'],user['id'],now))
        decision=current(db,box,tid,mid)
        if stored and selected==mid and summary.get('reply_state') in {'pending','no_reply'}:
            summary.update(reply_state='pending',latest_customer_message_id=mid);summary.pop('disposition',None)
            summary=apply(summary,decision)
            db.execute('UPDATE mail_threads SET state=?,summary=? WHERE mailbox=? AND id=?',
                       (summary['reply_state'],json.dumps(summary,ensure_ascii=False),box,tid))
        return decision


def list_filter(mailbox,query,scope):
    from app.mail_archive import CUTOFF_MS
    where='d.mailbox=? AND d.active=1';args=[mailbox]
    if scope=='recent':
        where+=" AND coalesce(json_extract(d.summary,'$.received_ms'),0)>=?";args.append(CUTOFF_MS)
    if query.strip():
        where+=' AND instr(lower(d.summary),lower(?))>0';args.append(query.strip())
    return where,args


def search(archive,query,offset,limit,scope='archive',sort=None):
    where,args=list_filter(archive.mailbox,query,scope)
    with archive.connection() as db:
        total=db.execute('SELECT count(*) FROM mail_dispositions d WHERE '+where,args).fetchone()[0]
        order='updated_at DESC,message_id'
        if sort:
            order="coalesce(json_extract(summary,'$.latest_customer_ms'),json_extract(summary,'$.received_ms')) "+('DESC' if sort=='newest' else 'ASC')+' NULLS LAST,message_id'
        rows=db.execute('SELECT d.* FROM mail_dispositions d WHERE '+where+' ORDER BY '+order+' LIMIT ? OFFSET ?',args+[limit,offset])
        threads=[]
        for row in rows:
            summary=json.loads(row['summary'])
            summary.pop('ticket_triage',None)
            summary.pop('triage_input_hash',None)
            decision={k:row[k] for k in ('thread_id','message_id','revision','actor','actor_id','updated_at')}
            threads.append({**summary,'customer_received_ms':summary.get('latest_customer_ms') or summary.get('received_ms'),
                            'channel':'official','channel_label':'官网邮箱','disposition':{**decision,'active':True}})
    return {'threads':threads,'total':total,'next_offset':offset+len(threads) if offset+len(threads)<total else None}


def audit(archive,tid):
    with archive.connection() as db:
        return [dict(r) for r in db.execute('SELECT thread_id,message_id,revision,action,actor,actor_id,updated_at FROM mail_disposition_events WHERE mailbox=? AND thread_id=? ORDER BY updated_at DESC',(archive.mailbox,tid))]


def active(tid,mid):
    from app import main
    from app.mail_sync import store
    if not mid or main.get_settings().state_backend!='sqlite':
        return False
    archive=store()
    with archive.connection() as db:
        decision=current(db,archive.mailbox,tid,mid)
    return bool(decision and decision['active'])
