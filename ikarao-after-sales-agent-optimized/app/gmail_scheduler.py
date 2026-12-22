"""Quota admission for one workbench process. Only opaque scope keys live in queues."""
import math
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

lane = ContextVar('gmail_scheduler_lane', default='interactive')
deadline = ContextVar('gmail_tick_deadline', default=None)
operation = ContextVar('gmail_operation', default=None)
PRIORITY = {'interactive': 0, 'auto_scan': 1, 'mirror': 2, 'document': 3}
BACKGROUND = {'mirror', 'document'}
WEIGHTS = {
    'getProfile': 1, 'history.list': 2, 'labels.list': 1,
    'threads.list': 5, 'messages.list': 5, 'drafts.list': 5,
    'messages.get': 5, 'messages.attachments.get': 5,
    'threads.get': 10, 'drafts.get': 10, 'drafts.create': 10, 'drafts.update': 10,
    'drafts.send': 100, 'messages.send': 100,
}


def setting(name, default, low, high):
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return max(low,min(high,default))


class WindowEnded(TimeoutError):
    """Checkpoint the tick without treating local admission pressure as a Gmail error."""


@dataclass
class Bucket:
    tokens: float
    updated: float

    def refill(self, now, rate, cap):
        self.tokens = min(cap, self.tokens + max(0, now-self.updated)*rate)
        self.updated = now


@dataclass(eq=False)
class Ticket:
    project: str
    user: str
    priority: str
    created: float
    ready_at: float = 0.


class Scheduler:
    def __init__(self, clock=time.monotonic, wait=None):
        self.clock = clock
        self.condition = threading.Condition()
        self.wait = wait or self.condition.wait
        self.buckets = {}
        self.queue = []
        self.background_active = {}
        self.last_batch = {}

    def limits(self, ticket, project_factor, user_factor):
        user_rate = setting('GMAIL_MAILBOX_UNITS_PER_SEC', 40, 1, 250)
        burst = setting('GMAIL_MAILBOX_BURST_UNITS', 60, 1, 250)
        project_rate = setting('GMAIL_PROJECT_UNITS_PER_SEC', 80, 1, 20000)
        project_burst = setting('GMAIL_PROJECT_BURST_UNITS', 120, 1, 20000)
        yield ticket.project, project_rate*project_factor, max(1,project_burst*project_factor)
        yield ticket.user, user_rate*user_factor, max(1,burst*user_factor)
        if ticket.priority in BACKGROUND:
            rate = setting('GMAIL_BACKGROUND_UNITS_PER_SEC', 20, 1, user_rate)
            yield ticket.user+'-bg', rate*user_factor, max(1,min(rate,burst)*user_factor)

    def rank(self, t, now):
        # FIFO once aged. A stream of interactive arrivals cannot reset an older ticket's age.
        rank = max(-1, PRIORITY[t.priority] - int((now-t.created)//2))
        return rank, t.created

    def available_lane(self, ticket):
        limit = setting('GMAIL_BACKGROUND_CONCURRENCY', 1, 1, 4)
        return ticket.priority not in BACKGROUND or self.background_active.get(ticket.user, 0) < limit

    @contextmanager
    def admit(self, keys, methods, *, batch=False, factors=lambda:(1.,1.), check=lambda:None):
        cost = sum(WEIGHTS.get(m.removeprefix('gmail.users.'),5) if isinstance(m,str) else 5 for m in methods)
        t = Ticket(keys['project'],keys['user'],lane.get(),self.clock())
        background = t.priority in BACKGROUND
        limit = deadline.get()
        with self.condition:
            self.queue.append(t)
            try:
                while True:
                    now = self.clock()
                    if limit is not None and now >= limit:
                        raise WindowEnded('sync_time_budget')
                    # A mailbox repaying debt must not freeze other mailboxes in its project.
                    heads={}
                    for candidate in self.queue:
                        if candidate.project!=t.project or not self.available_lane(candidate):
                            continue
                        head=heads.get(candidate.user)
                        if head is None or self.rank(candidate,now)<self.rank(head,now):
                            heads[candidate.user]=candidate
                    eligible=(head for head in heads.values() if head.ready_at<=now+1e-9)
                    first=min(eligible,key=lambda q:self.rank(q,now),default=None)
                    if first is t:
                        check()
                        balances = []
                        delay = 0.
                        for key, rate, cap in self.limits(t, *factors()):
                            bucket = self.buckets.setdefault(key,Bucket(cap,now))
                            bucket.refill(now,rate,cap)
                            # Over-burst sends borrow the difference; the next request repays it.
                            reserve=min(10.,cap*.2) if t.priority!='interactive' and key in (t.user,t.project) else 0.
                            wait=(min(cap,cost+reserve)-bucket.tokens)/rate
                            if key!=t.project and wait>1e-9:
                                t.ready_at=max(t.ready_at,now+min(wait,.25))
                            delay = max(delay,wait)
                            balances.append(bucket)
                        if batch:
                            interval = setting('GMAIL_BATCH_MIN_INTERVAL_MS',250,0,5000)/1000
                            delay = max(delay,self.last_batch.get(t.user,-math.inf)+interval-now)
                        if delay <= 1e-9:
                            for bucket in balances:
                                bucket.tokens -= cost
                            if background:
                                self.background_active[t.user] = self.background_active.get(t.user,0)+1
                            if batch:
                                self.last_batch[t.user] = now
                            break
                    else:
                        delay = max(.001,min(.1,t.ready_at-now)) if t.ready_at>now else .1
                    self.wait(min(delay,0.25,max(0,limit-now) if limit is not None else 0.25))
            finally:
                self.queue.remove(t)
                self.condition.notify_all()
        try:
            yield
        finally:
            with self.condition:
                if background:
                    self.background_active[t.user] -= 1
                self.condition.notify_all()


scheduler = Scheduler()


def reset():
    """Only call between tests when there are no active transports."""
    global scheduler
    scheduler = Scheduler()


@contextmanager
def dispatch(methods, *, batch=False):
    from app import gmail_quota, main
    keys = gmail_quota._keys(main.get_settings())
    op = operation.get()
    def factors():
        state=gmail_quota.gate_status(op)
        if state['delay']:
            raise gmail_quota.CoolingDown(state['delay'])
        return state['project_factor'],state['user_factor']
    with scheduler.admit(keys,methods,batch=batch,factors=factors):
        from app import mailboxes
        mailboxes.recheck()
        main.verify_leases()
        from app.mail_sync import fence
        guard=fence.get()
        if guard:guard()
        limit = deadline.get()
        if limit is not None and time.monotonic() >= limit:
            raise WindowEnded('sync_time_budget')
        probe = gmail_quota.claim_probe(op,len(methods))
        result = {}
        try:
            yield result
        except BaseException as exc:
            if isinstance(exc,Exception):
                gmail_quota.record(exc,op or 'discovery')
            gmail_quota.finish_probe(probe,False)
            raise
        else:
            gmail_quota.finish_probe(probe,not result.get('refused'))
