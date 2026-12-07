"""Read-only offline holdout report. No application settings, Gmail or model access."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sqlite3

from app.learning import digest, split_for


def report(path, mailbox, split='holdout'):
    if split not in ('development','holdout'):
        raise ValueError('Unknown split')
    db = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
    groups = defaultdict(list)
    try:
        for (data,) in db.execute('SELECT data FROM cases WHERE scope=?',(digest(mailbox.strip().lower()),)):
            row = json.loads(data)
            if row['split'] != split or split_for(row['group']) != split:
                continue
            key = (row['model'],row['rules_version'],row['scoring_version'],row['ranking_version'])
            groups[key].append(row)
    finally:
        db.close()
    versions = []
    for (model,rules,scoring,ranking), rows in groups.items():
        known = [r for r in rows if r['outcome']!='unknown']
        rounds = [r['metrics']['rounds'] for r in rows if r['metrics'].get('rounds') is not None]
        versions.append(dict(model=model,rules_version=rules,scoring_version=scoring,ranking_version=ranking,
            goals=len(rows), groups=len({r['group'] for r in rows}), unknown=len(rows)-len(known),
            resolved_rate_known_only=sum(r['outcome']=='resolved' for r in known)/len(known) if known else None,
            avoidable_followup_rate=rounds.count(False)/len(rounds) if rounds else None,
            critical_errors=sum(r['critical_error'] for r in rows)))
    return dict(split=split,status='observed' if versions else 'no_data',versions=versions)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('database',type=Path)
    cli.add_argument('--mailbox',required=True)
    cli.add_argument('--split',choices=('development','holdout'),default='holdout')
    args = cli.parse_args()
    print(json.dumps(report(args.database,args.mailbox,args.split),indent=2))
