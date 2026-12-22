"""Durable handoff from incremental Gmail ingestion to the per-mailbox job worker."""
import hashlib
import json

from app import mailboxes
from app.mail_sync import store


def key(mailbox, thread, message, generation):
    return json.dumps(['inbound-draft', mailbox, thread, message, generation], separators=(',', ':'))


def active_job(ops, mailbox, thread, message):
    state=ops.auto_scan(mailbox)
    if not state.get('enabled'):
        return None
    dedupe=key(mailbox,thread,message,state['generation'])
    job=ops.get('job:'+hashlib.sha256(dedupe.encode()).hexdigest()[:32])
    if job and job['status'] in ('queued','running') and job['payload']['mailbox_revision']==mailboxes.version():
        return job
    return None


def dispatch(ops, state):
    """A crash between enqueue and acknowledgement replays the same deduplicated job."""
    from app.reply_quality import batch_reply_choice
    archive=store()
    with archive.connection() as db:
        rows=db.execute("""SELECT q.thread_id,q.message_id,t.state,t.summary FROM mail_inbound_draft q
            LEFT JOIN mail_threads t ON t.mailbox=q.mailbox AND t.id=q.thread_id
            WHERE q.mailbox=? AND NOT EXISTS (
                SELECT 1 FROM mail_repair r WHERE r.mailbox=q.mailbox AND r.thread_id=q.thread_id)
            ORDER BY q.rowid LIMIT ?""",
            (archive.mailbox, max(1,min(20,state.get('max_threads',5))))).fetchall()
    if not rows:
        return 0
    cutoff=max(state.get('received_after_ms') or 0,archive.state().get('inbound_draft_since_ms',0))
    queued=0
    for thread,message,reply_state,raw in rows:
        summary=json.loads(raw or '{}')
        if (state.get('enabled') and reply_state=='pending' and summary.get('latest_customer_message_id')==message
                and int(summary.get('latest_customer_ms') or 0)>cutoff
                and not summary.get('has_agent_draft') and summary.get('priority_code')!='away_receipt'):
            payload=dict(thread_id=thread,message_id=message,mailbox=archive.mailbox,mailbox_revision=mailboxes.version(),
                         auto_generation=state['generation'],received_after_ms=state['received_after_ms'],
                         reply_language=batch_reply_choice(state),thread_versions={thread:summary.get('gmail_history_id')})
            _,created=ops.enqueue('inbound_draft',payload,key(archive.mailbox,thread,message,state['generation']))
            queued+=int(created)
        with archive.connection() as db:
            db.execute('DELETE FROM mail_inbound_draft WHERE mailbox=? AND thread_id=? AND message_id=?',
                       (archive.mailbox,thread,message))
    return queued
