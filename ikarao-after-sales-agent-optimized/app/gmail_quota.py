"""Shared Gmail cooldowns. Persist only deadlines and non-identifying diagnostics."""
import hashlib
import json
import logging
import math
import random
import re
import time
import threading
import uuid
from collections import Counter
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
from types import SimpleNamespace


_http_counts = Counter()
_counts_lock = threading.Lock()
_window_started = time.monotonic()


def count_response(method_id, status):
    """Aggregate completed Gmail HTTP responses. Never retain a URI, ID or payload."""
    if not isinstance(method_id,str) or not re.fullmatch(r'gmail\.users(?:\.[A-Za-z]+){1,4}',method_id):
        return
    from app import mailboxes
    binding = mailboxes.current.get()
    box = binding.box['id'] if binding else 'default'
    now = time.monotonic()
    global _window_started
    with _counts_lock:
        completed = None
        if now-_window_started >= 60:
            completed = dict(_http_counts)
            elapsed = round(now-_window_started)
            _http_counts.clear()
            _window_started = now
        _http_counts[box,method_id,status] += 1
    if completed:
        log = logging.getLogger(__name__)
        for (mailbox,method,code),count in completed.items():
            log.info('Gmail responses mailbox=%s method=%s status=%s count=%s window_s=%s',
                     mailbox,method,code,count,elapsed)


def counted_request(*args,quota_keys=None,**kwargs):
    from googleapiclient.http import HttpRequest
    request = HttpRequest(*args,**kwargs)
    method_id = request.methodId
    from app import gmail_scheduler
    execute = request.execute
    def admitted_execute(*args, **kwargs):
        with identity(quota_keys or _bound_keys.get()), gmail_scheduler.dispatch([method_id]):
            return execute(*args, **kwargs)
    request.execute = admitted_execute
    request.add_response_callback(lambda response:count_response(method_id,response.status))
    return request


class CoolingDown(TimeoutError):
    def __init__(self, seconds):
        super().__init__('gmail_rate_limited')
        self.resp = SimpleNamespace(status=429)
        self.seconds = seconds


def _header_delay(exc):
    headers = getattr(exc, 'resp', {})
    value = (headers.get('retry-after') or headers.get('Retry-After')) if hasattr(headers,'get') else None
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        try:
            return max(0, math.ceil(parsedate_to_datetime(str(value)).timestamp() - time.time()))
        except (ValueError, TypeError, OverflowError):
            return None


def retry_after(exc):
    if isinstance(exc, CoolingDown):
        return exc.seconds
    delay = _header_delay(exc)
    # Gmail can give a precise UTC retry time in the JSON error message.
    try:
        message = json.loads(exc.content)['error']['message']
        match = re.search(r'\bretry after\s+(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)', message, re.I)
        if match:
            deadline = datetime.fromisoformat(match[1].upper().replace('Z','+00:00'))
            return max(delay or 0, math.ceil(deadline.timestamp() - time.time()))
    except (AttributeError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return delay or 0


def error_details(exc):
    try:
        error = json.loads(getattr(exc, 'content', b'{}'))['error']
        return {item.get('reason') for item in error.get('errors', [])}, json.dumps(error).lower()
    except (KeyError, ValueError, TypeError, AttributeError):
        return set(), ''


def _scope_hint(exc):
    status = getattr(getattr(exc, 'resp', None), 'status', None)
    if status not in (403, 429):
        return ''
    reasons,detail = error_details(exc)
    if status == 403 and not reasons.intersection({'userRateLimitExceeded', 'rateLimitExceeded', 'quotaExceeded'}):
        return ''
    if status == 429 and 'mail sending' in detail:
        return 'send'
    if 'userRateLimitExceeded' in reasons or re.search(r'per[ _-]?user|per[ _-]?mailbox', detail):
        return 'user'
    if re.search(r'per[ _-]?project|project[ _-]?(quota|limit)',detail):
        return 'project'
    return 'unspecified'


def scope(exc):
    hint = _scope_hint(exc)
    return 'user' if hint == 'unspecified' else hint


call_attempt = ContextVar('gmail_call_attempt', default=None)
_bound_keys=ContextVar('gmail_quota_keys',default=None)


def identity_keys(client_id, support_email):
    project = client_id.partition('-')[0]
    def key(value):
        return 'gmail-cooldown:' + hashlib.sha256(value.encode()).hexdigest()
    user = project + '\0' + support_email.strip().lower()
    return {'project':key(project), 'user':key(user), 'send':key(user+'\0send')}


def _keys(settings):
    return _bound_keys.get() or identity_keys(settings.gmail_client_id,settings.support_email)


@contextmanager
def identity(keys):
    token=_bound_keys.set(keys)
    try:
        yield
    finally:
        _bound_keys.reset(token)


class SingleProbeRequired(Exception):
    """The batch executor must subdivide before touching the transport."""


def gate_keys(operation=None):
    from app import main
    keys=_keys(main.get_settings())
    return [v for k,v in keys.items() if k!='send' or operation=='send_review_snapshot']


def _factor(row,now):
    start=row.get('ramp_start',0)
    if start:
        return min(1.,row.get('factor',.25)+.10*int(max(0.,now-start)//300))
    return row.get('factor',.25) if row.get('until') else 1.


def gate_status(operation=None):
    from app import main
    ops=main.base_operations()
    rows=[ops.get(k) or {} for k in gate_keys(operation)]
    now=time.time()
    end=max(max(r.get('until',0),r.get('probe_until',0)) for r in rows)
    return dict(project_factor=_factor(rows[0],now),user_factor=min(_factor(r,now) for r in rows[1:]),
                delay=max(0,math.ceil(end-now)),
                probe=any(r.get('until',0)>0 for r in rows),
                factor=min(_factor(r,now) for r in rows),
                protected=any(r.get('count',0)>=3 and _factor(r,now)<1 for r in rows))


def remaining(operation=None):
    return gate_status(operation)['delay']


def claim_probe(operation, count):
    """CAS over the project and mailbox scopes, including a crash-expiring probe lease."""
    from app import main
    keys=gate_keys(operation)
    ops=main.base_operations()
    if not any((ops.get(k) or {}).get('until') for k in keys):
        return None
    owner=uuid.uuid4().hex
    def claim(rows):
        now=time.time()
        writes={}
        for k in keys:
            row=rows[k] or {}
            wait=max(row.get('until',0),row.get('probe_until',0))-now
            if wait>0:raise CoolingDown(max(1,math.ceil(wait)))
            if row.get('until'):
                if count!=1:raise SingleProbeRequired()
                writes[k]={**row,'probe_owner':owner,'probe_until':now+90}
        return writes,(owner,list(writes)) if writes else None
    return ops._atomic_multi(keys,claim)


def finish_probe(probe, success):
    if not probe:return
    from app import main
    owner,keys=probe
    def finish(rows):
        writes={}
        now=time.time()
        for k in keys:
            row=rows[k] or {}
            if row.get('probe_owner')!=owner:continue
            value={**row,'probe_until':0,'probe_owner':''}
            if success:
                value.update(until=0,ramp_start=now,factor=min(.25,row.get('factor',.25)))
            else:
                value.update(until=now+5,ramp_start=0)
            writes[k]=value
        return writes,None
    main.base_operations()._atomic_multi(keys,finish)


def check(operation=None):
    delay = remaining(operation)
    if delay:
        raise CoolingDown(delay)


def record(exc, operation):
    """Only actual service refusals extend a deadline. Concurrent failures count once."""
    from app import main, mailboxes
    if isinstance(exc, CoolingDown):
        return exc.seconds
    hint = _scope_hint(exc)
    target = 'user' if hint == 'unspecified' else hint
    if not target:
        return 0
    key = _keys(main.get_settings())[target]
    now = time.time()
    attempt = call_attempt.get()
    if hasattr(exc, '_gmail_recorded_delay'):
        if attempt is not None and getattr(exc, '_gmail_recorded_attempt', None) is attempt:
            return exc._gmail_recorded_delay
        if attempt is None and abs(now - getattr(exc, '_gmail_recorded_at', -1)) < 1:
            return exc._gmail_recorded_delay
    def update(old):
        old = old or {}
        recovering = _factor(old,now)<1
        count = old.get('count',0) if recovering or now<=old.get('until',0)+300 else 0
        factor = old.get('factor',.25)
        if old.get('until',0) <= now:
            factor=max(1/64,_factor(old,now)*.5) if recovering else .25
            count += 1
            base = min(840, 60 * 2**min(count-1, 4))
            until = now + base + random.uniform(0, min(60,base/10))
        else:
            until = old['until']
        until = max(until, now + retry_after(exc))
        return {'kind':'gmail_cooldown','until':until,'count':count,'factor':factor}, (math.ceil(until-now),count)
    delay,count = main.base_operations()._atomic(key, update)
    exc._gmail_recorded_attempt = attempt
    exc._gmail_recorded_at,exc._gmail_recorded_delay=now,delay
    if count>=3:
        from app.stability import alert
        alert('gmail_low_rate_protection')
    match = re.search(r'/users/[^/]+/(messages|threads|drafts|history|profile|labels|settings)(?:/[^/?]+/(attachments))?', str(getattr(exc,'uri','')))
    resource = (match[2] or match[1]) if match else 'unknown'
    binding = mailboxes.current.get()
    box = binding.box['id'] if binding else 'default'
    reasons,_ = error_details(exc)
    reason = ','.join(sorted(reasons & {'rateLimitExceeded','userRateLimitExceeded','quotaExceeded'})) or 'unspecified'
    logging.getLogger(__name__).warning('Gmail quota mailbox=%s operation=%s resource=%s status=%s cooldown_scope=%s retry_s=%s reason=%s provider_scope_hint=%s provider_retry_after_header_s=%s',
        box, operation, resource, exc.resp.status, target, delay, reason, hint, _header_delay(exc))
    return delay
