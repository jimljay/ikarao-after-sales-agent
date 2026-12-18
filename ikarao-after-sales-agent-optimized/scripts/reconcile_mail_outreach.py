"""Preview or apply automatic campaign scores to recent pending local mirror rows."""
import argparse
import json
from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3
import zlib

from app.mail_outreach import campaign_only
from app.mail_priority import fields, projection, scoped_input


def reconcile(db, *, apply=False):
    totals = Counter()
    keys = db.execute("SELECT mailbox,id FROM mail_threads WHERE recent=1 AND state='pending'").fetchall()
    for mailbox, tid in keys:
        totals['examined'] += 1
        row = db.execute("SELECT summary,snapshot,updated FROM mail_threads WHERE mailbox=? AND id=? "
                         "AND recent=1 AND state='pending'", (mailbox, tid)).fetchone()
        if not row:
            totals['stale'] += 1
            continue
        raw, snapshot, updated = row
        summary = json.loads(raw)
        mid = summary.get('latest_customer_message_id')
        if not mid or summary.get('reply_state') != 'pending' or not snapshot:
            continue
        view = json.loads(zlib.decompress(snapshot))
        turns = [t for t in view.get('turns', []) if not t.get('is_draft') and t.get('role') != 'draft']
        if not turns or turns[-1].get('id') != mid:
            continue
        context = scoped_input(view, mid, mailbox)
        if not context or not campaign_only(context, mailbox):
            continue
        totals['campaigns'] += 1
        if fields(summary, mid)['priority_source'] == 'manual':
            totals['manual_preserved'] += 1
            continue
        score = projection(view, summary, mailbox)
        if score.get('priority_code') != 'promotion' or score['business_priority'] != 1:
            totals['skipped'] += 1
            continue
        revised = {**summary, **score}
        if revised == summary:
            totals['already_current'] += 1
            continue
        totals['eligible'] += 1
        if apply:
            with db:
                changed = db.execute("UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=? "
                                     "AND recent=1 AND state='pending' AND updated=? AND summary=? AND snapshot=?",
                                     (json.dumps(revised, ensure_ascii=False), mailbox, tid, updated, raw, snapshot))
                totals['updated' if changed.rowcount else 'stale'] += 1
    return dict(totals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    options = parser.parse_args()
    uri = options.db.resolve().as_uri() + ('?mode=rw' if options.apply else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        print(json.dumps(reconcile(db, apply=options.apply), sort_keys=True))


if __name__ == '__main__':
    main()
