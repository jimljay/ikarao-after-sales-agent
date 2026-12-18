"""Initialize only existing pending mirror rows for campaign review."""
import json
import zlib
from collections import Counter
from app.mail_priority import projection, scoped_input
from app.mail_ad_gate import inputs, queue_deadline, score_context


def reconcile(db, *, apply=False, mailbox=None, limit=128):
    where = "recent=1 AND state='pending' AND json_type(summary,'$.ad_input') IS NULL"
    args = []
    if mailbox:
        where += ' AND mailbox=?'
        args.append(mailbox)
    keys = db.execute('SELECT mailbox,id FROM mail_threads WHERE '+where+' ORDER BY latest_ms DESC LIMIT ?',
                      (*args,limit)).fetchall()
    totals = Counter()
    for box,tid in keys:
        row=db.execute("SELECT summary,snapshot,updated FROM mail_threads WHERE mailbox=? AND id=? AND "+where,
                       (box,tid,*args)).fetchone()
        if not row:
            continue
        raw,packed,updated=row
        old=json.loads(raw)
        try:
            view=json.loads(zlib.decompress(packed)) if packed else {}
            context=score_context(view,old.get('latest_customer_message_id'),box)
            source=inputs(context,box) if context else None
        except (ValueError,zlib.error,TypeError,AttributeError):
            view,source={},None
            totals['unreadable_snapshot']+=1
        changes={'ad_input':source[0] if source else ''}
        if source and source[1][-1].get('_prior_rule'):
            changes['ad_prior_key']=source[0]
        # Prior outreach closed the timer and erased actual deadlines. Restore only
        # its local projection. Manual overrides and all draft/state history survive.
        if old.get('priority_code')=='promotion':
            changes.update(projection(view,old,box))
            changes['ad_pending_until']=queue_deadline() if changes.get('ad_can_suppress') else 0
        totals['examined']+=1
        if changes['ad_input']:
            totals['eligible']+=1
        if apply:
            with db:
                n=db.execute('UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=? AND '+where+
                             ' AND updated=? AND summary=? AND snapshot IS ?',
                             (json.dumps({**old,**changes},ensure_ascii=False),box,tid,*args,updated,raw,packed)).rowcount
                totals['prepared' if n else 'stale']+=1
    return dict(totals)
