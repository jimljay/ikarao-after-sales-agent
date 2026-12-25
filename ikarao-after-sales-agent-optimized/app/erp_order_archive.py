"""Durable, authorization-bound order facts on the workbench's existing data volume."""
import hashlib
import json
import time
import uuid

FRESH_SECONDS = 86400
ORDER_LEASE = 90
SCHEMA = """
CREATE TABLE IF NOT EXISTS erp_order_archive (
    mailbox TEXT NOT NULL, authority TEXT NOT NULL, buyer TEXT NOT NULL,
    platform TEXT NOT NULL, shop TEXT NOT NULL, order_id TEXT NOT NULL,
    facts TEXT NOT NULL, saved_at REAL NOT NULL,
    PRIMARY KEY(mailbox,authority,buyer,platform,shop,order_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS erp_order_versions (
    mailbox TEXT NOT NULL, authority TEXT NOT NULL, buyer TEXT NOT NULL,
    platform TEXT NOT NULL, shop TEXT NOT NULL, order_id TEXT NOT NULL,
    facts TEXT NOT NULL, saved_at REAL NOT NULL,
    PRIMARY KEY(mailbox,authority,buyer,platform,shop,order_id,saved_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS erp_order_index (
    mailbox TEXT NOT NULL, authority TEXT NOT NULL, buyer TEXT NOT NULL,
    lookup_id TEXT NOT NULL, platform TEXT NOT NULL DEFAULT '', shop TEXT NOT NULL DEFAULT '',
    order_id TEXT NOT NULL DEFAULT '', checked_at REAL NOT NULL DEFAULT 0,
    lease TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(mailbox,authority,buyer,lookup_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS erp_order_denials (
    issuer TEXT PRIMARY KEY, denied_at REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS erp_order_backoff (
    issuer TEXT PRIMARY KEY, blocked INTEGER NOT NULL, failures INTEGER NOT NULL, retry_at REAL NOT NULL
) WITHOUT ROWID;
"""


def archive_authority(settings, issuer):
    from app import mailboxes

    if not issuer:
        return ''
    bound = mailboxes.current.get()
    box = bound.box if bound else {}
    grant = box.get('grant_enc') or settings.gmail_refresh_token or ''
    grant = grant if isinstance(grant, bytes) else grant.encode()
    source = [issuer, settings.support_email.casefold(), box.get('id','default'),
              hashlib.sha256(grant).hexdigest()]
    return hashlib.sha256(json.dumps(source).encode()).hexdigest()


class OrderArchive:
    def __init__(self, store, email):
        self.store = store
        self.email = email
        buyer = hashlib.sha256(json.dumps([store.authority, email.strip().casefold()]).encode()).hexdigest()
        self.scope = (store.mailbox,store.authority,buyer)

    def read(self, order, *, fresh=False):
        if not self.store.authority:
            return None
        with self.store.db() as db:
            row = db.execute('''SELECT a.facts,a.saved_at,a.platform,a.order_id FROM erp_order_index i JOIN erp_order_archive a
                USING(mailbox,authority,buyer,platform,shop,order_id)
                WHERE i.mailbox=? AND i.authority=? AND i.buyer=? AND i.lookup_id=?
                AND a.saved_at>coalesce((SELECT denied_at FROM erp_order_denials WHERE issuer=?),0)
                AND NOT EXISTS(SELECT 1 FROM erp_order_backoff WHERE issuer=? AND blocked=1)''',
                (*self.scope,order,self.store.issuer,self.store.issuer)).fetchone()
        if row is None or (fresh and row['saved_at'] < time.time()-FRESH_SECONDS):
            return None
        return {**json.loads(row['facts']), 'saved_at':row['saved_at'], 'platform':row['platform'], 'canonical':row['order_id']}

    def checked_at(self, order):
        with self.store.db() as db:
            row=db.execute('SELECT checked_at FROM erp_order_index '
                           'WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=?',
                           (*self.scope,order)).fetchone()
        return row[0] if row else 0

    def retry_at(self):
        with self.store.db() as db:
            row = db.execute('SELECT retry_at FROM erp_order_backoff WHERE issuer=?',(self.store.issuer,)).fetchone()
        return row[0] if row else 0

    def can_request(self):
        return self.retry_at() <= time.time()

    def access_revoked(self):
        with self.store.db() as db:
            row = db.execute('SELECT blocked FROM erp_order_backoff WHERE issuer=?',(self.store.issuer,)).fetchone()
        return bool(row and row[0])

    def claim(self, order, *, force=False):
        """Reserve an exact query across different threads and background workers."""
        now = time.time()
        token = uuid.uuid4().hex
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            changed=db.execute('''INSERT INTO erp_order_index(mailbox,authority,buyer,lookup_id,lease,lease_until)
                VALUES (?,?,?,?,?,?) ON CONFLICT DO UPDATE SET lease=excluded.lease,lease_until=excluded.lease_until
                WHERE lease_until<=? AND (? OR checked_at<=? OR
                checked_at<coalesce((SELECT denied_at FROM erp_order_denials WHERE issuer=?),0))''',
                (*self.scope,order,token,now+ORDER_LEASE,now,force,now-FRESH_SECONDS,self.store.issuer))
            return token if changed.rowcount else ''

    def release(self, db, order, token):
        db.execute('''UPDATE erp_order_index SET lease='',lease_until=0
            WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=? AND lease=?''',
            (*self.scope,order,token))

    def store_result(self, db, order, token, matched, now):
        row=db.execute('''SELECT 1 FROM erp_order_index
            WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=? AND lease=?''',
            (*self.scope,order,token)).fetchone()
        if row is None:
            return
        if matched is None:
            # Authorization, exact-match or scope changed. Hide old aliases, keep the stored record.
            previous=db.execute('''SELECT platform,shop,order_id FROM erp_order_index
                WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=?''',(*self.scope,order)).fetchone()
            if previous and previous['order_id']:
                db.execute('''UPDATE erp_order_index SET platform='',shop='',order_id='',checked_at=?
                    WHERE mailbox=? AND authority=? AND buyer=? AND platform=? AND shop=? AND order_id=?''',
                    (now,*self.scope,*previous))
            db.execute('''UPDATE erp_order_index SET platform='',shop='',order_id='',checked_at=?,lease='',lease_until=0
                WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=? AND lease=?''',
                (now,*self.scope,order,token))
            return

        platform,shop,canonical=matched['platform'],matched['store_id'],matched['canonical']
        payload={key:matched[key] for key in ('channel','model','link_ids','ship_serial','items') if key in matched}
        encoded=json.dumps(payload,ensure_ascii=False,separators=(',',':'),sort_keys=True)
        row_key=(*self.scope,platform,shop,canonical)
        # Preserve changed evidence, but a successful check of identical facts
        # updates only the last verified time.
        db.execute('''INSERT OR IGNORE INTO erp_order_versions SELECT * FROM erp_order_archive
            WHERE mailbox=? AND authority=? AND buyer=? AND platform=? AND shop=? AND order_id=? AND facts<>?''',
            (*row_key,encoded))
        db.execute('''INSERT INTO erp_order_archive VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT DO UPDATE SET facts=excluded.facts,saved_at=excluded.saved_at''',
            (*row_key,encoded,now))
        db.execute('''UPDATE erp_order_index SET platform=?,shop=?,order_id=?,checked_at=?,lease='',lease_until=0
            WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=? AND lease=?''',
            (platform,shop,canonical,now,*self.scope,order,token))
        for alias in set(matched.get('aliases',[]))-{order}:
            previous=db.execute('''SELECT platform,shop,order_id FROM erp_order_index
                WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=?''',(*self.scope,alias)).fetchone()
            target=(platform,shop,canonical)
            if previous and tuple(previous)!=target:
                # Do not choose between two stores' alias results. Only an exact
                # query of the alias may subsequently give it a live pointer.
                db.execute('''UPDATE erp_order_index SET platform='',shop='',order_id='',checked_at=?
                    WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=? AND lease_until<=?''',
                    (now,*self.scope,alias,now))
                continue
            db.execute('''INSERT INTO erp_order_index(mailbox,authority,buyer,lookup_id,platform,shop,order_id,checked_at)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET checked_at=excluded.checked_at WHERE lease_until<=?''',
                (*self.scope,alias,*target,now,now))

    def finish(self, db, captures, failure, now):
        for order,(token,verified,complete) in captures.items():
            if complete:
                self.store_result(db,order,token,verified,now)
            else:
                self.release(db,order,token)
        if failure == 'permission_denied':
            db.execute('''INSERT INTO erp_order_denials VALUES (?,?)
                ON CONFLICT DO UPDATE SET denied_at=max(erp_order_denials.denied_at,excluded.denied_at)''',
                (self.store.issuer,now))
        if failure in {'rate_limited','permission_denied'}:
            paused = db.execute('SELECT blocked,failures FROM erp_order_backoff WHERE issuer=?',
                                (self.store.issuer,)).fetchone()
            failures = min((paused['failures'] if paused else 0)+1,6)
            blocked = int(failure=='permission_denied' or bool(paused and paused['blocked']))
            wait = max(600 if blocked else 120, min(3600,60 * 2**failures))
            db.execute('''INSERT INTO erp_order_backoff VALUES (?,?,?,?)
                ON CONFLICT DO UPDATE SET blocked=excluded.blocked,failures=excluded.failures,
                retry_at=max(erp_order_backoff.retry_at,excluded.retry_at)''',
                (self.store.issuer,blocked,failures,now+wait))
        elif not failure and any(complete for _,_,complete in captures.values()):
            db.execute('DELETE FROM erp_order_backoff WHERE issuer=? AND retry_at<=?',(self.store.issuer,now))
