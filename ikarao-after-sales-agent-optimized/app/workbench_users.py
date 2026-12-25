"""Private local accounts and revocable sessions for the shared-mailbox workbench.

No default passwords. The first administrator needs a short-lived setup grant
issued by the authenticated local launcher. Never package this database.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid


class AccountError(ValueError):
    pass


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def login_key(value: str) -> str:
    return unicodedata.normalize('NFKC', value).strip().casefold()


def password_hash(password: str) -> str:
    if len(password) < 4 or len(password) > 256:
        raise AccountError('密码至少 4 位，支持四位数字密码。')
    salt = secrets.token_hex(16)
    value = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return f'scrypt${salt}${value}'


def password_matches(password: str, stored: str) -> bool:
    try:
        kind, salt, expected = stored.split('$')
        if kind != 'scrypt' or len(password) > 256:
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
        return hmac.compare_digest(expected, actual)
    except (ValueError, TypeError):
        return False


class UserStore:
    def __init__(self, path: str, *, initialize: bool = True):
        self.path = path
        if initialize:
            self._schema(path)

    from app.stability_schema import once

    @once
    def _schema(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users (
              id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
              password TEXT NOT NULL, role TEXT NOT NULL, active INTEGER NOT NULL,
              created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions (
              token TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS setup_grants (token TEXT PRIMARY KEY, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS login_attempts (
              bucket TEXT PRIMARY KEY, failures INTEGER NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS account_audit (
              id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
              target TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS approval_owners (
              token TEXT PRIMARY KEY, actor TEXT NOT NULL, expires REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
            ''')
            missing_users={'revision','name_login'}-{r['name'] for r in db.execute('PRAGMA table_info(users)')}
            missing_audit={'actor_id','target_id','details'}-{r['name'] for r in db.execute('PRAGMA table_info(account_audit)')}
            if missing_users or missing_audit:
                db.execute('BEGIN IMMEDIATE')
                # Recheck under the writer lock if another process just upgraded.
                columns={r['name'] for r in db.execute('PRAGMA table_info(users)')}
                for column in sorted(missing_users-columns):
                    db.execute('ALTER TABLE users ADD COLUMN '+column+' INTEGER NOT NULL DEFAULT 0')
                columns={r['name'] for r in db.execute('PRAGMA table_info(account_audit)')}
                for column in sorted(missing_audit-columns):
                    db.execute('ALTER TABLE account_audit ADD COLUMN '+column+' TEXT NOT NULL DEFAULT ""')
        os.chmod(path, 0o600)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.create_function('login_key',1,login_key,deterministic=True)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def public(row):
        return {**{k: row[k] for k in ('id', 'username', 'name', 'role', 'active')},'revision':row['revision'] if 'revision' in row.keys() else 0}

    @staticmethod
    def display_name(name):
        name=name.strip()
        if not login_key(name) or len(name)>64 or any(unicodedata.category(c)=='Cc' for c in name):
            raise AccountError('姓名须为 1–64 个字符，不能含换行或控制字符。')
        return name

    @staticmethod
    def legacy_username(username):
        username=username.strip().lower()
        if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{2,63}',username):
            raise AccountError('旧用户名需为 3–64 位英文、数字、点、下划线或短横线。')
        return username

    @staticmethod
    def require_admin(db,actor):
        if actor.get('id')=='operator' and actor.get('role')=='admin':
            return
        row=db.execute('SELECT role,active FROM users WHERE id=?',(actor.get('id'),)).fetchone()
        if not row or not row['active'] or row['role']!='admin':
            raise AccountError('此操作仅当前有效管理员可用。')

    @classmethod
    def identity_for_write(cls,db,name,username,old=None):
        # Omitted username follows the name only for new name-based accounts.
        # Existing members retain the alias used before name login was added.
        name=cls.display_name(name)
        if old is None:
            name_based = username is None
        else:
            name_based = bool(old['name_login']) and username in (None, old['username'])
        if name_based:
            alias=name
        else:
            alias=cls.legacy_username(username if username is not None else old['username'])
        uid=old['id'] if old else ''
        for field,value in [('name',name),('username',alias)]:
            key=login_key(value)
            if old and login_key(old[field])==key:
                continue  # A pre-existing collision must not block disabling an account.
            occupied=db.execute('SELECT 1 FROM users WHERE id<>? AND (login_key(name)=? OR login_key(username)=?) LIMIT 1',
                                (uid,key,key)).fetchone()
            if occupied:
                raise AccountError('姓名已被其他账号的姓名或原用户名使用，请换一个姓名。' if field=='name'
                                   else '该用户名已被其他账号使用。')
        return alias,name,int(name_based)

    def initialized(self):
        with self.connection() as db:
            return bool(db.execute('SELECT 1 FROM users LIMIT 1').fetchone())

    def grant_setup(self):
        token = secrets.token_urlsafe(32)
        with self.connection() as db:
            db.execute('DELETE FROM setup_grants WHERE expires<?', (time.time(),))
            db.execute('INSERT INTO setup_grants VALUES (?,?)', (digest(token), time.time()+600))
        return token

    @staticmethod
    def audit(db, actor, action, target, actor_id, target_id, details=None):
        db.execute('INSERT INTO account_audit(id,actor,action,target,created_at,actor_id,target_id,details) VALUES (?,?,?,?,?,?,?,?)',
                   (uuid.uuid4().hex, actor, action, target, time.time(),actor_id,target_id,json.dumps(details or {},ensure_ascii=False)))

    def setup(self, grant: str, username: str, name: str, password: str):
        hashed = password_hash(password)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            valid = db.execute('SELECT 1 FROM setup_grants WHERE token=? AND expires>?',
                               (digest(grant), time.time())).fetchone()
            if not valid or db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
                raise AccountError('初始化链接无效或已完成设置，请重新运行启动脚本或使用账号登录。')
            username,name,mode=self.identity_for_write(db,name,username)
            uid = uuid.uuid4().hex
            db.execute('INSERT INTO users(id,username,name,password,role,active,created_at,name_login) VALUES (?,?,?,?,?,?,?,?)',
                       (uid, username, name, hashed, 'admin', 1, time.time(),mode))
            db.execute('DELETE FROM setup_grants')
            self.audit(db, username, 'initial_admin_created', username, uid, uid)
        return uid

    def login(self, username: str, password: str, address: str, *, by_name=False):
        key=login_key(username)
        # Serialize the check and counter update, including scrypt. This closes
        # the parallel-login loophole; small-team login volume is negligible.
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            # Record the issuance timestamp only after the writer lock is held
            # so it is strictly ordered after any preceding revocation.
            now = time.time()
            db.execute('DELETE FROM login_attempts WHERE expires<?', (now,))
            db.execute('DELETE FROM sessions WHERE expires<?', (now,))
            if by_name:
                # Both namespaces count, including disabled members. A password
                # must never determine which owner an ambiguous name means.
                matches = db.execute(
                    'SELECT id FROM users WHERE login_key(name)=? OR login_key(username)=? LIMIT 2',
                    (key, key),
                ).fetchall()
            else:
                # The explicit legacy login field resolves only actual usernames.
                # New members have their name in this field for old API clients.
                matches = db.execute(
                    'SELECT id FROM users WHERE (name_login=0 AND username=?) '
                    'OR (name_login=1 AND login_key(username)=?) LIMIT 2',
                    (username.strip().lower(), key),
                ).fetchall()
            uid = matches[0]['id'] if key and len(matches)==1 else None
            # Keep the original per-input bucket during upgrade and share the
            # account limit across all valid spellings and legacy aliases.
            buckets=[digest('ip:'+address),digest('user:'+key)]
            if uid:buckets.append(digest('account:'+uid))
            for bucket, limit in zip(buckets, (30, 6, 6)):
                row = db.execute('SELECT failures FROM login_attempts WHERE bucket=?', (bucket,)).fetchone()
                if row and row['failures'] >= limit:
                    return None, True
            row = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
            # Always perform one KDF, even for unknown accounts.
            stored = row['password'] if row else 'scrypt$'+'00'*16+'$'+'00'*64
            valid = password_matches(password, stored)
            if not row or not row['active'] or not valid:
                for bucket in buckets:
                    db.execute('INSERT INTO login_attempts VALUES (?,1,?) ON CONFLICT(bucket) '
                               'DO UPDATE SET failures=failures+1', (bucket, now+900))
                return None, False
            db.executemany('DELETE FROM login_attempts WHERE bucket=?',[(b,) for b in buckets])
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO sessions VALUES (?,?,?)', (digest(token), row['id'], now+43200))
            self.audit(db,row['username'],'login',row['username'],uid,uid)
            return (token, self.public(row)), False

    def session(self, token: str):
        if not token or len(token) > 128:
            return None
        with self.connection() as db:
            row = db.execute('SELECT users.* FROM sessions JOIN users ON users.id=sessions.user_id '
                             'WHERE token=? AND expires>? AND active=1', (digest(token), time.time())).fetchone()
        return self.public(row) if row else None

    # ------------------------------------------------------------------
    # Read-only session/user metadata for forward_auth and Online Chat.
    # These helpers never create/upgrade schema and never write the DB.
    # ------------------------------------------------------------------

    @contextmanager
    def _read_connection(self):
        if not self.path or not Path(self.path).is_file():
            raise sqlite3.OperationalError('workbench users database missing')
        db = sqlite3.connect(f'file:{Path(self.path)}?mode=ro', uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    def _session_meta_from_row(self, row, session_hash: str):
        if row is None:
            return None
        expires_at = float(row['expires'])
        return {
            'actor': self.public(row),
            'session_id': session_hash,
            'expires_at': expires_at,
            'issued_at': expires_at - 43200.0,
        }

    def session_with_meta(self, raw_token: str):
        if not raw_token or len(raw_token) > 128:
            return None
        return self.session_by_hash_with_meta(digest(raw_token))

    def session_by_hash_with_meta(self, session_hash: str):
        if not isinstance(session_hash, str) or len(session_hash) != 64:
            return None
        if any(ch not in '0123456789abcdef' for ch in session_hash):
            return None
        try:
            with self._read_connection() as db:
                row = db.execute(
                    'SELECT users.*, sessions.expires AS session_expires '
                    'FROM sessions JOIN users ON users.id=sessions.user_id '
                    'WHERE sessions.token=? AND sessions.expires>? AND users.active=1',
                    (session_hash, time.time()),
                ).fetchone()
        except (sqlite3.Error, OSError):
            return None
        if row is None:
            return None
        # Normalize 'expires' key expected by _session_meta_from_row.
        data = dict(row)
        data['expires'] = data.pop('session_expires')
        return self._session_meta_from_row(data, session_hash)

    def get_active_user(self, user_id: str):
        if not isinstance(user_id, str) or not user_id or len(user_id) > 128:
            return None
        try:
            with self._read_connection() as db:
                row = db.execute(
                    'SELECT * FROM users WHERE id=? AND active=1 LIMIT 1', (user_id,)
                ).fetchone()
        except (sqlite3.Error, OSError):
            return None
        return self.public(row) if row else None

    def list_active_colleagues(self):
        try:
            with self._read_connection() as db:
                rows = db.execute(
                    "SELECT * FROM users WHERE active=1 AND role IN ('staff','admin') "
                    "ORDER BY created_at, id"
                ).fetchall()
        except (sqlite3.Error, OSError):
            return []
        return [self.public(row) for row in rows]

    def session_hashes_for_user(self, user_id: str):
        if not isinstance(user_id, str) or not user_id:
            return []
        try:
            with self._read_connection() as db:
                rows = db.execute(
                    'SELECT token FROM sessions WHERE user_id=? ORDER BY expires DESC',
                    (user_id,),
                ).fetchall()
        except (sqlite3.Error, OSError):
            return []
        return [row['token'] for row in rows]

    def logout(self, token: str):
        self.logout_with_revocation(token)

    def logout_with_revocation(self, token: str):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            revoked_at = time.time()
            row = db.execute(
                'SELECT token,user_id FROM sessions WHERE token=?', (digest(token),)
            ).fetchone()
            session_ids = []
            user_id = None
            if row:
                session_ids = [row['token']]
                user_id = row['user_id']
                db.execute('DELETE FROM sessions WHERE token=?', (row['token'],))
            db.commit()
        return {
            'user_id': user_id,
            'session_ids': session_ids,
            'revoked_at': revoked_at,
            'revoke_user': False,
            'reason': 'logout',
        }

    def users(self):
        with self.connection() as db:
            return [self.public(row) for row in db.execute('SELECT * FROM users ORDER BY created_at')]

    def add(self, actor: dict, username: str, name: str, password: str, role: str):
        if role not in ('staff', 'admin'):
            raise AccountError('无效角色。')
        hashed = password_hash(password)
        try:
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                self.require_admin(db,actor)
                username,name,mode=self.identity_for_write(db,name,username)
                uid=uuid.uuid4().hex
                db.execute('INSERT INTO users(id,username,name,password,role,active,created_at,name_login) VALUES (?,?,?,?,?,?,?,?)',
                           (uid, username, name, hashed, role, 1, time.time(),mode))
                self.audit(db,actor['username'],'account_created',username,actor['id'],uid)
        except sqlite3.IntegrityError:
            raise AccountError('该登录名称已被使用。') from None

    def update(self, actor: dict, uid: str, name: str, role: str, active: bool, password: str = '',username: str | None = None,revision: int | None = None):
        self.update_with_revocation(
            actor,
            uid,
            name,
            role,
            active,
            password,
            username,
            revision,
        )

    def update_with_revocation(self, actor: dict, uid: str, name: str, role: str, active: bool, password: str = '',username: str | None = None,revision: int | None = None):
        if role not in ('staff', 'admin'):
            raise AccountError('无效角色。')
        hashed = password_hash(password) if password else ''
        try:
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                revoked_at = time.time()
                self.require_admin(db,actor)
                old = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
                if not old:raise AccountError('账号不存在。')
                if revision is not None and old['revision']!=revision:raise AccountError('账号资料已更新，请重新打开后修改。')
                new_username,name,mode=self.identity_for_write(db,name,username,old)
                if old['role'] == 'admin' and old['active'] and (role != 'admin' or not active):
                    count = db.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]
                    if count <= 1:raise AccountError('至少保留一名启用的管理员。')
                db.execute('UPDATE users SET username=?,name=?,role=?,active=?,password=?,name_login=?,revision=revision+1 WHERE id=?',
                           (new_username,name, role, int(active), hashed or old['password'],mode,uid))
                session_ids = [
                    row['token']
                    for row in db.execute(
                        'SELECT token FROM sessions WHERE user_id=? ORDER BY expires DESC',
                        (uid,),
                    ).fetchall()
                ]
                db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
                self._clear_username_attempts(db,old['username'],new_username)
                self._clear_username_attempts(db,old['name'],name)
                self.audit(db, actor['username'], 'account_updated_sessions_revoked', old['username'],actor['id'],uid,
                           {'old_username':old['username'],'new_username':new_username})
                db.commit()
        except sqlite3.IntegrityError:raise AccountError('该用户名已存在，原账号和登录状态未修改。') from None
        return {
            'user_id': uid,
            'session_ids': session_ids,
            'revoked_at': revoked_at,
            'revoke_user': True,
            'reason': 'account_updated',
        }

    @staticmethod
    def _clear_username_attempts(db,old,new):
        if old!=new:db.execute('DELETE FROM login_attempts WHERE bucket IN (?,?)',(digest('user:'+login_key(old)),digest('user:'+login_key(new))))

    def edit_profile(self,actor,revision,username,name,current_token):
        result = self.edit_profile_with_revocation(
            actor, revision, username, name, current_token
        )
        return result['token'], result['user']

    def edit_profile_with_revocation(self,actor,revision,username,name,current_token):
        new_token=secrets.token_urlsafe(32)
        try:
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                revoked_at = time.time()
                old=db.execute('SELECT * FROM users WHERE id=? AND active=1',(actor['id'],)).fetchone()
                session=db.execute('SELECT expires FROM sessions WHERE token=? AND user_id=? AND expires>?',
                    (digest(current_token),actor['id'],time.time())).fetchone()
                if not old or not session:raise AccountError('当前登录已失效，请重新登录后修改账号。')
                if old['revision']!=revision:raise AccountError('账号资料已更新，请重新打开后修改。')
                username,name,mode=self.identity_for_write(db,name,username,old)
                db.execute('UPDATE users SET username=?,name=?,name_login=?,revision=revision+1 WHERE id=?',(username,name,mode,actor['id']))
                # Rotate the current authenticated session and revoke other
                # copies without making the user abandon their open composer.
                session_ids = [
                    row['token']
                    for row in db.execute(
                        'SELECT token FROM sessions WHERE user_id=? ORDER BY expires DESC',
                        (actor['id'],),
                    ).fetchall()
                ]
                db.execute('DELETE FROM sessions WHERE user_id=?',(actor['id'],))
                db.execute('INSERT INTO sessions VALUES (?,?,?)',(digest(new_token),actor['id'],session['expires']))
                self._clear_username_attempts(db,old['username'],username)
                self._clear_username_attempts(db,old['name'],name)
                self.audit(db,old['username'],'own_profile_updated',username,actor['id'],actor['id'],
                    {'old_username':old['username'],'new_username':username,'old_name':old['name'],'new_name':name})
                updated=db.execute('SELECT * FROM users WHERE id=?',(actor['id'],)).fetchone()
                db.commit()
            return {
                'token': new_token,
                'user': self.public(updated),
                'user_id': actor['id'],
                'session_ids': session_ids,
                'revoked_at': revoked_at,
                'revoke_user': False,
                'reason': 'profile_updated',
            }
        except sqlite3.IntegrityError:raise AccountError('该用户名已存在，原账号和登录状态未修改。') from None

    def change_password(self, actor: dict, old_password: str, new_password: str):
        self.change_password_with_revocation(actor, old_password, new_password)

    def change_password_with_revocation(self, actor: dict, old_password: str, new_password: str):
        hashed = password_hash(new_password)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            revoked_at = time.time()
            row = db.execute('SELECT username,password FROM users WHERE id=? AND active=1', (actor['id'],)).fetchone()
            if not row or not password_matches(old_password, row['password']):
                raise AccountError('原密码不正确。')
            db.execute('UPDATE users SET password=?,revision=revision+1 WHERE id=?', (hashed, actor['id']))
            session_ids = [
                r['token']
                for r in db.execute(
                    'SELECT token FROM sessions WHERE user_id=? ORDER BY expires DESC',
                    (actor['id'],),
                ).fetchall()
            ]
            db.execute('DELETE FROM sessions WHERE user_id=?', (actor['id'],))
            self.audit(db,row['username'],'password_changed',row['username'],actor['id'],actor['id'])
            db.commit()
        return {
            'user_id': actor['id'],
            'session_ids': session_ids,
            'revoked_at': revoked_at,
            'revoke_user': True,
            'reason': 'password_changed',
        }

    def audit_log(self, offset=0):
        with self.connection() as db:
            rows = db.execute('SELECT actor,action,target,created_at,actor_id,target_id,details FROM account_audit '
                              'ORDER BY created_at DESC LIMIT 51 OFFSET ?', (offset,)).fetchall()
        return {'events': [dict(r,details=json.loads(r['details']) if r['details'] else {}) for r in rows[:50]], 'next_offset': offset+50 if len(rows)>50 else None}

    def bind_approval(self, token: str, actor: str):
        with self.connection() as db:
            db.execute('DELETE FROM approval_owners WHERE expires<?', (time.time(),))
            db.execute('INSERT OR REPLACE INTO approval_owners VALUES (?,?,?)',
                       (digest(token), actor, time.time()+86400))

    def owns_approval(self, token: str, actor: str):
        with self.connection() as db:
            return bool(db.execute('SELECT 1 FROM approval_owners WHERE token=? AND actor=? AND expires>?',
                                   (digest(token), actor, time.time())).fetchone())
