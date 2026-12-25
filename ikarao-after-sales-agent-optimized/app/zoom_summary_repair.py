"""Operator-only one-version Zoom summary repair. Usage: python -m app.zoom_summary_repair."""
import argparse
from datetime import datetime
import asyncio
import json
import re
import time
import uuid

from fastapi import HTTPException

from app import zoom_call_summary as summary
from app import zoom_personal_media as personal
from app.zoom_user_history import key as history_key

HISTORY_KEY = re.compile(r'zoom_history_[a-f0-9]{64}')
SUMMARY_KEY = re.compile(r'zoom802_summary_[a-f0-9]{64}')


def plan_one(store, target, requested=None, finished_before=None):
    now = time.time()
    personal.member_grant(target, 'transcript', now)
    history = store.get(history_key(target)) or {}
    if not 0 <= now-history.get('synced_at', 0) < 600:
        return {'status': 'source_unavailable'}
    for key, _ in personal.bindings_by_key(history, store, target):
        if requested and key != requested:
            continue
        try:
            source = summary.repair_source(store, target, key)
        except HTTPException:
            continue
        if not source or not summary.usable(source):
            continue
        version = summary.summary_key(source)
        job = store.get(version) or {}
        attempts = job.get('attempt', 0)
        if (job.get('status') != 'failed' or job.get('summary') is not None
                or attempts < 3 or (not requested and attempts != 3)
                or job.get('available_at', 0) > now
                or (finished_before is not None and job.get('available_at', 0) >= finished_before)):
            continue
        return {'status': 'eligible', 'history_key': key, 'summary_key': version,
                'expected_attempt': attempts, 'operation_id': uuid.uuid4().hex}
    return {'status': 'no_eligible_failure'}


async def run_one(store, settings, target, history, version, expected_attempt, operation, *, provider=None):
    try:
        source = await asyncio.to_thread(summary.repair_source, store, target, history)
    except HTTPException:
        return {'status': 'source_unavailable'}
    if not source or summary.summary_key(source) != version:
        return {'status': 'source_changed_or_unavailable'}
    await summary.generate(store, settings, source, provider, retry=(operation, expected_attempt))
    job = store.get(version) or {}
    if job.get('repair_id') != operation:
        return {'status': 'already_ready' if job.get('status') == 'ready' else 'not_claimed'}
    if job.get('status') == 'failed' and job.get('available_at', 0) > time.time():
        return {'status': 'in_progress'}
    diagnostics = job.get('diagnostics', [])
    state = {'status': job['status'], 'attempt': job['attempt']}
    if diagnostics and diagnostics[-1].get('attempt') == job['attempt']:
        state['diagnostic'] = diagnostics[-1]
    else:
        state['status'] = 'interrupted'
    return state


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    except (ValueError, OverflowError):
        pass
    raise argparse.ArgumentTypeError('Use ISO 8601 with a timezone')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    plan = subs.add_parser('plan', help='Inspect one authorized failed version without sending it to the model')
    plan.add_argument('--history-key')
    plan.add_argument('--finished-before', type=timestamp, help='Upper limit for the failure cohort')
    run = subs.add_parser('run', help='Run one exact failed version once')
    run.add_argument('--history-key', required=True)
    run.add_argument('--summary-key', required=True)
    run.add_argument('--expected-attempt', type=int, required=True)
    run.add_argument('--operation-id', type=uuid.UUID, required=True)
    args = parser.parse_args(argv)
    if args.action == 'plan' and not args.history_key and args.finished_before is None:
        parser.error('Specify a failure cohort or one history key')
    if args.history_key and not HISTORY_KEY.fullmatch(args.history_key):
        parser.error('Invalid history key format')
    if args.action == 'run' and (not SUMMARY_KEY.fullmatch(args.summary_key)
                                or args.expected_attempt < 3 or args.operation_id.version != 4):
        parser.error('Invalid summary key, expected attempt or operation UUID')

    from app.config import Settings
    from app.operations import OperationsStore

    store = None
    try:
        settings = Settings.from_env()
        target = summary.target_802()
        if not target or not summary.configured(settings):
            outcome = {'status': 'not_configured'}
        else:
            store = OperationsStore(settings.state_backend, settings.operations_db_path)
            if args.action == 'plan':
                outcome = plan_one(store, target, args.history_key, args.finished_before)
            else:
                outcome = asyncio.run(run_one(store, settings, target, args.history_key, args.summary_key,
                                              args.expected_attempt, args.operation_id.hex))
    except HTTPException:
        outcome = {'status': 'source_unavailable'}
    except Exception:
        outcome = {'status': 'operator_error'}
    finally:
        if store is not None:
            store.close()
    print(json.dumps(outcome, ensure_ascii=False))
    return 0 if outcome['status'] in ('eligible', 'ready', 'already_ready') else 1


if __name__ == '__main__':
    raise SystemExit(main())
