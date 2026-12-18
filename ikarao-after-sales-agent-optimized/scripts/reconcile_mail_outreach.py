"""Seed legacy pending mirror rows for model adjudication. Dry run by default."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from app.mail_ad_backfill import reconcile


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    parser.add_argument('--apply',action='store_true')
    options=parser.parse_args()
    with closing(sqlite3.connect(options.db.resolve().as_uri()+('?mode=rw' if options.apply else '?mode=ro'),uri=True)) as db:
        print(json.dumps(reconcile(db,apply=options.apply),sort_keys=True))
