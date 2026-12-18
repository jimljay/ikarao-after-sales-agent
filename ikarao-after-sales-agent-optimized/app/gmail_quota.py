"""Shared Gmail cooldowns. Persist only deadlines and non-identifying diagnostics."""
import hashlib
import json
import logging
import math
import random
import re
import time
import threading
from collections import Counter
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


def counted_request(*args,**kwargs):
    from googleapiclient.http import HttpRequest
    request = HttpRequest(*args,**kwargs)
    method_id = request.methodId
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
    if delay is not None:
        return delay
    # Gmail can give a precise UTC retry time in the JSON error message.
    try:
        message = json.loads(exc.content)['error']['message']
        match = re.search(r'\bretry after\s+(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)', message, re.I)
        if match:
            deadline = datetime.fromisoformat(match[1].upper().replace('Z','+00:00'))
            return max(0, math.ceil(deadline.timestamp() - time.time()))
    except (AttributeError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return 0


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


def _keys(settings):
    project = settings.gmail_client_id.partition('-')[0]
    def key(value):
        return 'gmail-cooldown:' + hashlib.sha256(value.encode()).hexdigest()
    user = project + '\0' + settings.support_email.lower()
    return {'project':key(project), 'user':key(user), 'send':key(user+'\0send')}


def remaining(operation=None):
    from app import main
    ops = main.base_operations()
    deadlines = [(ops.get(key) or {}).get('until', 0) for scope,key in _keys(main.get_settings()).items()
                 if scope != 'send' or operation == 'send_review_snapshot']
    return max(0, math.ceil(max(deadlines) - time.time()))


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
    def update(old):
        old = old or {}
        count = old.get('count', 0) if now <= old.get('until',0) + 300 else 0
        if old.get('until',0) <= now:
            count += 1
            base = min(840, 60 * 2**min(count-1, 4))
            until = now + base + random.uniform(0, min(60,base/10))
        else:
            until = old['until']
        until = max(until, now + retry_after(exc))
        return {'kind':'gmail_cooldown','until':until,'count':count}, math.ceil(until-now)
    delay = main.base_operations()._atomic(key, update)
    match = re.search(r'/users/[^/]+/(messages|threads|drafts|history|profile|labels|settings)(?:/[^/?]+/(attachments))?', str(getattr(exc,'uri','')))
    resource = (match[2] or match[1]) if match else 'unknown'
    binding = mailboxes.current.get()
    box = binding.box['id'] if binding else 'default'
    reasons,_ = error_details(exc)
    reason = ','.join(sorted(reasons & {'rateLimitExceeded','userRateLimitExceeded','quotaExceeded'})) or 'unspecified'
    logging.getLogger(__name__).warning('Gmail quota mailbox=%s operation=%s resource=%s status=%s cooldown_scope=%s retry_s=%s reason=%s provider_scope_hint=%s provider_retry_after_header_s=%s',
        box, operation, resource, exc.resp.status, target, delay, reason, hint, _header_delay(exc))
    return delay
