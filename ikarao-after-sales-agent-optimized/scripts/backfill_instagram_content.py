"""Dry-run by default. Apply and roll back only type metadata matched to verified IG messages."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.instagram_content import LABELS

BRAND = '17841459783364728'


def short(value):
    return hashlib.sha256(value.encode()).hexdigest()[:20]


def planned(db, evidence):
    result = []
    matched = set()
    counts = Counter()
    for tkey, thread_data, mkey, msg_data in db.execute("""
        SELECT t.key,t.data,m.key,m.data FROM operations t JOIN operations m
        ON m.kind='social-messages:'||json_extract(t.data,'$.id') WHERE t.kind=?
    """, ('social-thread:instagram:' + BRAND,)):
        t, m = json.loads(thread_data), json.loads(msg_data)
        pair = (short(m['id']), short(tkey))
        kind = evidence.get(pair)
        if not kind:
            continue
        if pair in matched or t.get('channel') != 'instagram' or t.get('asset_id') != BRAND:
            raise ValueError('duplicate or conflicting evidence')
        matched.add(pair)
        if m.get('withdrawn') or m.get('text') or m.get('attachment_types') or m.get('content_types'):
            counts['protected_or_done'] += 1
            continue
        current = (t.get('last_mid') == m['id'] and not t.get('last_withdrawn') and not t.get('last_message'))
        result.append(dict(message=mkey, thread=tkey, mid=m['id'], kind=kind,
                           fields={k:m[k] for k in ('content_types',) if k in m},
                           summary={k:t[k] for k in ('last_message',) if k in t} if current else None))
        counts[kind] += 1
        counts['summaries'] += int(current)
    counts['missing'] = len(evidence)-len(matched)
    counts['eligible'] = len(result)
    return result, dict(counts)


def replace_field(row, name, original):
    if name in original:
        row[name] = original[name]
    else:
        row.pop(name, None)


def update(db, entries, undo=False):
    changed = Counter()
    for ent in entries:
        def get(key):
            row = db.execute('select data from operations where key=?',(key,)).fetchone()
            return json.loads(row[0]) if row else None
        def put(key,row):
            db.execute('update operations set data=? where key=?',(json.dumps(row,ensure_ascii=False),key))
        m = get(ent['message'])
        t = get(ent['thread'])
        if (not t or t.get('asset_id') != BRAND or t.get('channel') != 'instagram' or not m
                or m.get('kind') != 'social-messages:'+t['id'] or m.get('id') != ent['mid']
                or m.get('withdrawn') or m.get('text') or m.get('attachment_types')):
            continue
        kind = ent['kind']
        if undo:
            if m.get('content_types') != [kind]:
                continue
            replace_field(m,'content_types',ent['fields'])
        else:
            if m.get('content_types'):
                continue
            m['content_types'] = [kind]
        put(ent['message'],m)
        changed['messages'] += 1
        if ent['summary'] is not None and t.get('last_mid')==m['id'] and not t.get('last_withdrawn'):
            if undo and t.get('last_message')==LABELS[kind]:
                replace_field(t,'last_message',ent['summary'])
            elif not undo and not t.get('last_message'):
                t['last_message']=LABELS[kind]
            else:
                continue
            put(ent['thread'],t)
            changed['summaries'] += 1
    return dict(changed)


def run():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',required=True,type=Path)
    p.add_argument('--evidence',type=Path)
    group = p.add_mutually_exclusive_group()
    group.add_argument('--apply',metavar='NEW_UNDO_FILE',type=Path)
    group.add_argument('--rollback',metavar='UNDO_FILE',type=Path)
    a=p.parse_args()
    mode='rw' if a.apply or a.rollback else 'ro'
    db=sqlite3.connect(a.database.resolve().as_uri()+'?mode='+mode,uri=True,timeout=8)
    try:
        db.execute('begin immediate' if mode=='rw' else 'begin')
        if a.rollback:
            backup=json.loads(a.rollback.read_text())
            if backup.get('brand') != BRAND:
                raise ValueError('wrong backup')
            print('rollback',update(db,backup['entries'],True))
        else:
            if not a.evidence:
                p.error('--evidence required')
            raw=a.evidence.read_bytes()
            if hashlib.sha256(raw).hexdigest()!='89b547e77e9e727e257b50d62e52438db369a67805167e153906ae5831daf267':
                raise ValueError('evidence checksum mismatch')
            rows=json.loads(raw)
            evidence={(mid,thread):kind for mid,thread,kind in rows}
            if len(rows)!=644 or len(evidence)!=644 or set(evidence.values())-LABELS.keys():
                raise ValueError('invalid evidence file')
            entries,counts=planned(db,evidence)
            print('plan',counts)
            if a.apply and entries:
                with os.fdopen(os.open(a.apply,os.O_EXCL|os.O_CREAT|os.O_WRONLY,0o600),'w') as f:
                    json.dump(dict(brand=BRAND,entries=entries),f)
                    f.flush()
                    os.fsync(f.fileno())
                parent=os.open(a.apply.parent,os.O_RDONLY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
                print('applied',update(db,entries))
        db.commit()
    finally:
        db.close()


if __name__=='__main__':
    run()
