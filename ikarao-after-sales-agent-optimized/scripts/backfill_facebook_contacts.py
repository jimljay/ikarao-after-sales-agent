"""Resolve existing Messenger names from the configured Page. Dry run without --apply."""
import argparse
from collections import Counter
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from app.facebook_contacts import lookup, message_name, save_name, valid_name


def run(path, page, *, apply=False):
    from app.operations import OperationsStore
    from app.social_inbox import thread_kind
    # Open the original file in read-only mode first. A bad path must not create an empty store.
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        rows = db.execute("""SELECT json_extract(data,'$.peer_id'),json_extract(data,'$.peer_name'),
                    json_extract(data,'$.peer_name_verified'),json_extract(data,'$.last_mid') FROM operations WHERE kind=?""",
                          (thread_kind('facebook',page),)).fetchall()
    pending = {peer:mid for peer,name,verified,mid in rows if not (verified and valid_name(name))}
    counts = Counter(threads=len(rows),pending_before=len(pending))
    checked = int(time.time())
    names, unresolved = lookup(page,pending)
    for peer in list(unresolved):
        if unresolved[peer]=='no_exact_peer':
            try:
                name = message_name(page,peer,pending[peer])
            except Exception:
                # Stop individual requests after a provider failure; rerun for unresolved names later.
                counts['bound_message_lookup_interrupted']+=1
                break
            if name:
                names[peer]=(name,'bound_message')
                del unresolved[peer]
    counts.update(source for _,source in names.values())
    counts.update(unresolved.values())
    if apply and names:
        store = OperationsStore('sqlite',path)
        try:
            for peer,(name,source) in names.items():
                if save_name(store,page,peer,name,source,checked):
                    counts['saved']+=1
        finally:
            store.close()
    return dict(counts)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(os.environ['OPERATIONS_DB_PATH'],os.environ['META_PAGE_ID'],apply=args.apply)))
