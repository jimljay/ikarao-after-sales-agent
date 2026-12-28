"""Private durable composer files, customer records, follow-ups and rewrite jobs.

No method sends mail. Public tokens are unguessable and inactive until a human
confirms sending. The database and file directory must stay on the private volume.
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

BOOT = uuid.uuid4().hex
MAX_UPLOAD = 50 * 1024 * 1024
DIRECT_LIMIT = 18 * 1024 * 1024  # Leaves room for MIME/base64 and existing mail.
LINK_SECONDS = 30 * 86400


class FeatureConflict(ValueError): pass


def _job_live(value):
    if value.get('created',0)+690<time.time():return False
    if value.get('boot')==BOOT:return True
    pid=value.get('pid')
    if not pid or pid==os.getpid():return False
    try:os.kill(pid,0)
    except OSError:return False
    return True


class FeatureStore:
    def __init__(self, path, mailbox):
        self.path = str(path)
        self.mailbox = mailbox.lower()
        self.folder = Path(path).with_name('composer-files')
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(mailbox TEXT,user_id TEXT,value TEXT,revision INTEGER,
              PRIMARY KEY(mailbox,user_id));
            CREATE TABLE IF NOT EXISTS uploads(id TEXT PRIMARY KEY,mailbox TEXT,draft_id TEXT,actor TEXT,
              filename TEXT,mime TEXT,size INTEGER,token TEXT UNIQUE,created REAL,attached INTEGER DEFAULT 0,
              active INTEGER DEFAULT 0,expires REAL);
            CREATE INDEX IF NOT EXISTS upload_draft ON uploads(mailbox,draft_id);
            CREATE TABLE IF NOT EXISTS customers(mailbox TEXT,email TEXT,value TEXT,revision INTEGER,
              PRIMARY KEY(mailbox,email));
            CREATE TABLE IF NOT EXISTS customer_ingestions(mailbox TEXT,thread_id TEXT,email TEXT,fingerprint TEXT,
              PRIMARY KEY(mailbox,thread_id,email));
            CREATE TABLE IF NOT EXISTS followups(mailbox TEXT,thread_id TEXT,value TEXT,revision INTEGER,
              PRIMARY KEY(mailbox,thread_id));
            CREATE TABLE IF NOT EXISTS rewrites(id TEXT PRIMARY KEY,mailbox TEXT,draft_id TEXT,value TEXT);
            CREATE TABLE IF NOT EXISTS tracking(token TEXT PRIMARY KEY,mailbox TEXT,draft_id TEXT,
              active INTEGER DEFAULT 0,expires REAL,opened REAL,count INTEGER DEFAULT 0,message_id TEXT);
            CREATE UNIQUE INDEX IF NOT EXISTS track_draft ON tracking(mailbox,draft_id);
            CREATE TABLE IF NOT EXISTS feature_audit(id TEXT PRIMARY KEY,mailbox TEXT,actor TEXT,action TEXT,
              target TEXT,created REAL);
            CREATE TABLE IF NOT EXISTS send_previews(token TEXT PRIMARY KEY,mailbox TEXT,draft_id TEXT,actor TEXT,
              metadata TEXT,expires REAL);
            CREATE TABLE IF NOT EXISTS supplement_drafts(mailbox TEXT,thread_id TEXT,parent_revision TEXT,draft_id TEXT,
              PRIMARY KEY(mailbox,thread_id,parent_revision));
            ''')
        os.chmod(self.path, 0o600)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db: yield db
        finally: db.close()

    def audit(self, actor, action, target):
        with self.db() as db:
            db.execute('INSERT INTO feature_audit VALUES (?,?,?,?,?,?)',
                       (uuid.uuid4().hex, self.mailbox, actor, action, target, time.time()))

    def preview_folder(self):
        folder=Path(self.path).with_name('send-previews')
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        return folder

    def put_preview(self,token,draft_id,actor,snapshot,upload_ids,expires,*,upload_state=None):
        if not re.fullmatch(r'[a-f0-9]{32}',token):raise FeatureConflict('无效发送预览。')
        folder=self.preview_folder()
        with self.db() as db:
            expired=list(db.execute('SELECT token FROM send_previews WHERE expires<?',(time.time(),)))
            for row in expired:
                (folder/row['token']).unlink(missing_ok=True)
                db.execute('DELETE FROM send_previews WHERE token=?',(row['token'],))
        path=folder/token
        with path.open('x') as file:
            os.chmod(path,0o600);file.write(snapshot['raw'])
        try:
            with self.db() as db:db.execute('INSERT INTO send_previews VALUES (?,?,?,?,?,?)',
                (token,self.mailbox,draft_id,actor,json.dumps({'view':snapshot['view'],'body_format':'editable-v1','upload_ids':upload_ids,
                 'upload_state':upload_state,
                 'raw_sha256':hashlib.sha256(snapshot['raw'].encode()).hexdigest()},ensure_ascii=False),expires))
        except BaseException:path.unlink(missing_ok=True);raise

    def preview(self,token,draft_id,actor):
        with self.db() as db:
            row=db.execute('SELECT metadata FROM send_previews WHERE token=? AND mailbox=? AND draft_id=? AND actor=? AND expires>?',
                           (token,self.mailbox,draft_id,actor,time.time())).fetchone()
        if not row:raise FeatureConflict('发送预览已失效，请重新预览。原草稿未修改。')
        path=self.preview_folder()/token
        if not path.is_file():raise FeatureConflict('发送预览文件已失效，请重新预览。')
        metadata=json.loads(row[0]);raw=path.read_text()
        if metadata.get('raw_sha256')!=hashlib.sha256(raw.encode()).hexdigest():raise FeatureConflict('发送预览文件校验失败，请重新预览。')
        # Carry the server-validated adoption through the existing knowledge
        # audit allowlist. Never infer generation identity from the message body.
        view=metadata['view']
        preview_id=view.get('reviewed_preview_id')
        if isinstance(preview_id,str) and re.fullmatch(r'[0-9a-f]{32}',preview_id):
            view['knowledge_generation_id']=preview_id
        return {**metadata,'raw':raw}

    def discard_preview(self,token,actor):
        if not re.fullmatch(r'[a-f0-9]{32}',token):return
        with self.db() as db:
            row=db.execute('SELECT token FROM send_previews WHERE token=? AND mailbox=? AND actor=?',(token,self.mailbox,actor)).fetchone()
            if not row:return
            db.execute('DELETE FROM send_previews WHERE token=?',(token,))
        (self.preview_folder()/token).unlink(missing_ok=True)

    def supplement(self,tid,revision,draft_id=None):
        with self.db() as db:
            if draft_id is not None:
                db.execute('INSERT OR REPLACE INTO supplement_drafts VALUES (?,?,?,?)',(self.mailbox,tid,revision,draft_id))
            row=db.execute('SELECT draft_id FROM supplement_drafts WHERE mailbox=? AND thread_id=? AND parent_revision=?',
                           (self.mailbox,tid,revision)).fetchone()
        return row[0] if row else None

    def activate_selection(self,draft_id,identifiers,tracking):
        # Use the exact validity window as a compare-and-swap fence. Already
        # active links belong to an earlier attempt and must never be revoked.
        stamp=time.time()
        receipt={'mailbox':self.mailbox,'draft':draft_id,'links':[],
                 'until':stamp+LINK_SECONDS,'pixel_until':stamp+90*86400,'pixel':False}
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            selected=None if identifiers is None else set(identifiers)
            rows=db.execute('SELECT id,attached,active FROM uploads WHERE mailbox=? AND draft_id=?',
                            (self.mailbox,draft_id)).fetchall()
            for row in rows:
                if not (row['attached'] if selected is None else row['id'] in selected):continue
                if not row['active']:receipt['links'].append(row['id'])
                db.execute('UPDATE uploads SET active=1,expires=? WHERE mailbox=? AND draft_id=? AND id=?',
                           (receipt['until'],self.mailbox,draft_id,row['id']))
            if tracking:
                row=db.execute('SELECT active FROM tracking WHERE mailbox=? AND draft_id=?',(self.mailbox,draft_id)).fetchone()
                receipt['pixel']=bool(row and not row['active'])
                db.execute('UPDATE tracking SET active=1,expires=? WHERE mailbox=? AND draft_id=?',
                           (receipt['pixel_until'],self.mailbox,draft_id))
        return receipt

    def deactivate_selection(self,draft_id,identifiers,tracking,receipt=None):
        if not receipt or (receipt['mailbox'],receipt['draft'])!=(self.mailbox,draft_id):return 0
        changed=0
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for identifier in receipt['links']:
                if identifiers is not None and identifier not in identifiers:continue
                changed+=db.execute('UPDATE uploads SET active=0 WHERE mailbox=? AND draft_id=? AND id=? AND active=1 AND expires=?',
                                    (self.mailbox,draft_id,identifier,receipt['until'])).rowcount
            if tracking and receipt['pixel']:
                changed+=db.execute("UPDATE tracking SET active=0 WHERE mailbox=? AND draft_id=? AND active=1 AND expires=? AND COALESCE(message_id,'')=''",
                                    (self.mailbox,draft_id,receipt['pixel_until'])).rowcount
        return changed

    def stale_uploads(self,limit=100):
        with self.db() as db:
            return list(db.execute("""SELECT id,draft_id,actor FROM uploads WHERE mailbox=? AND attached=0
                AND active=0 AND created<? ORDER BY created LIMIT ?""",(self.mailbox,time.time()-48*3600,limit)))

    def expire_upload(self,row):
        identifier=row['id']
        if not re.fullmatch('[a-f0-9]{32}',identifier):return False
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            now=time.time()
            for preview in db.execute('SELECT metadata FROM send_previews WHERE mailbox=? AND draft_id=? AND expires>?',
                                      (self.mailbox,row['draft_id'],now)):
                try:
                    ids=json.loads(preview[0]).get('upload_ids')
                    if ids is None or not isinstance(ids,list) or identifier in ids:return False
                except (ValueError,TypeError,AttributeError):return False
            deleted=db.execute("""DELETE FROM uploads WHERE mailbox=? AND draft_id=? AND id=? AND actor=?
                                  AND attached=0 AND active=0 AND created<?""",
                               (self.mailbox,row['draft_id'],identifier,row['actor'],now-48*3600)).rowcount
        if deleted:(self.folder/identifier).unlink(missing_ok=True)
        return bool(deleted)

    def settings(self, uid):
        with self.db() as db:
            row = db.execute('SELECT value,revision FROM settings WHERE mailbox=? AND user_id=?',
                             (self.mailbox, uid)).fetchone()
        return {**(json.loads(row[0]) if row else {}), 'revision': row[1] if row else 0}

    def put_settings(self, uid, values, revision):
        self._put('settings', 'user_id', uid, values, revision)
        return self.settings(uid)

    def _put(self, table, key, identifier, values, revision):
        assert (table, key) in {('settings','user_id'), ('customers','email'), ('followups','thread_id')}
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f'SELECT revision FROM {table} WHERE mailbox=? AND {key}=?',
                             (self.mailbox, identifier)).fetchone()
            if (row[0] if row else 0) != revision:
                raise FeatureConflict('内容已由其他同事修改，请重新打开后保存。')
            db.execute(f'INSERT OR REPLACE INTO {table} VALUES (?,?,?,?)',
                       (self.mailbox, identifier, json.dumps(values, ensure_ascii=False), revision+1))

    def upload_rows(self, draft_id):
        with self.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM uploads WHERE mailbox=? AND draft_id=? ORDER BY created',
                                               (self.mailbox, draft_id))]

    def uploads(self, draft_id, actor):
        return [{k:r[k] for k in ('id','filename','mime','size','attached')} for r in self.upload_rows(draft_id)
                if r['attached'] or r['actor'] == actor]

    def upload_selection_state(self, draft_id, actor):
        # A preview can include unsaved edits to the current attachment selection.
        return {r['id']: r['attached'] for r in self.uploads(draft_id, actor)}

    def file(self, identifier):
        with self.db() as db:
            r = db.execute('SELECT * FROM uploads WHERE mailbox=? AND id=?', (self.mailbox, identifier)).fetchone()
        return dict(r) if r else None

    def public_file(self, token):
        with self.db() as db:
            r = db.execute('SELECT * FROM uploads WHERE token=? AND active=1 AND expires>?', (token,time.time())).fetchone()
        return dict(r) if r else None

    def upload_plan(self, draft_id, identifiers, actor, base_url, original_size=0):
        if len(set(identifiers)) != len(identifiers) or len(identifiers)>20:
            raise FeatureConflict('每封最多 20 个附件，请检查附件清单。')
        rows=[]
        for identifier in identifiers:
            r=self.file(identifier)
            if not r or r['draft_id'] != draft_id or (not r['attached'] and r['actor'] != actor):
                raise FeatureConflict('附件不存在或不属于这份草稿。')
            if not (self.folder/r['id']).is_file(): raise FeatureConflict('附件文件不完整，请重新上传。')
            rows.append(r)
        if sum(r['size'] for r in rows)>MAX_UPLOAD: raise FeatureConflict('上传附件合计超过 50 MB。')
        direct_total=original_size+sum(r['size'] for r in rows)
        result=[]
        for r in rows:
            ext=Path(r['filename']).suffix.lower()
            with (self.folder/r['id']).open('rb') as file:magic=file.read(4)
            direct = magic[:2]!=b'MZ' and direct_total<=DIRECT_LIMIT and ext in {'.jpg','.jpeg','.png','.gif','.webp','.pdf','.xlsx','.xls','.csv','.txt','.mp4','.mov','.webm'}
            result.append({**r,'mode':'attachment' if direct else 'link',
                           'url':base_url.rstrip('/')+'/review/public/files/'+r['token']})
        return result

    def attach(self, draft_id, identifiers):
        with self.db() as db:
            db.execute('UPDATE uploads SET attached=0 WHERE mailbox=? AND draft_id=?',(self.mailbox,draft_id))
            for identifier in identifiers:
                db.execute('UPDATE uploads SET attached=1 WHERE mailbox=? AND draft_id=? AND id=?',(self.mailbox,draft_id,identifier))

    def track(self, draft_id):
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO tracking(token,mailbox,draft_id,expires) VALUES (?,?,?,?)',
                       (secrets.token_urlsafe(32),self.mailbox,draft_id,time.time()+LINK_SECONDS))
            return dict(db.execute('SELECT * FROM tracking WHERE mailbox=? AND draft_id=?',(self.mailbox,draft_id)).fetchone())

    def activate(self, draft_id, message_id=''):
        # Called ONLY after authenticated, final human confirmation, never on GET/save/model jobs.
        with self.db() as db:
            db.execute('UPDATE uploads SET active=1,expires=? WHERE mailbox=? AND draft_id=? AND attached=1',
                       (time.time()+LINK_SECONDS,self.mailbox,draft_id))
            db.execute('UPDATE tracking SET active=1,expires=?,message_id=? WHERE mailbox=? AND draft_id=?',
                       (time.time()+90*86400,message_id,self.mailbox,draft_id))

    def open_event(self, token):
        with self.db() as db:
            db.execute('UPDATE tracking SET opened=COALESCE(opened,?),count=count+1 WHERE token=? AND active=1 AND expires>?',
                       (time.time(),token,time.time()))

    def tracking_status(self, draft_id):
        with self.db() as db:
            r=db.execute('SELECT active,opened,count,message_id FROM tracking WHERE mailbox=? AND draft_id=?',
                         (self.mailbox,draft_id)).fetchone()
        return dict(r) if r else None

    def customer(self,email):
        with self.db() as db:
            r=db.execute('SELECT value,revision FROM customers WHERE mailbox=? AND email=?',(self.mailbox,email)).fetchone()
        from app.profile_records import normalize
        return {**normalize(json.loads(r[0]) if r else {'fields':{},'purchases':[]}),'revision':r[1] if r else 0}

    def put_customer(self,email,value,revision):
        from app.profile_records import normalize
        value=normalize(value)
        self._put('customers','email',email,value,revision)
        return self.customer(email)

    def followup(self, tid):
        with self.db() as db:
            r=db.execute('SELECT value,revision FROM followups WHERE mailbox=? AND thread_id=?',(self.mailbox,tid)).fetchone()
        return {**(json.loads(r[0]) if r else {}),'revision':r[1] if r else 0}

    def put_followup(self,tid,value,revision):
        self._put('followups','thread_id',tid,value,revision)
        return self.followup(tid)

    def followups(self,mail_archive):
        with self.db() as db:
            rows=list(db.execute('SELECT thread_id,value,revision FROM followups WHERE mailbox=?',(self.mailbox,)))
        result=[]
        for r in rows:
            value=json.loads(r['value'])
            if value.get('state')!='scheduled':continue
            view=mail_archive.get(r['thread_id'])
            latest=max((int(t.get('received_ms',0)) for t in (view or {}).get('turns',[])
                        if not t.get('is_support') and t.get('role')!='support'),default=0)
            if latest>value.get('customer_baseline',0):
                try:self.put_followup(r['thread_id'],{**value,'state':'customer_replied'},r['revision'])
                except FeatureConflict:pass
                continue
            result.append({**value,'thread_id':r['thread_id'],'id':r['thread_id'],'revision':r['revision']})
        return sorted(result,key=lambda r:r['due_at'])

    def new_job(self, draft_id, revision, actor, kind='rewrite',reply_language='auto'):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute('SELECT value FROM rewrites WHERE mailbox=? AND draft_id=?',(self.mailbox,draft_id)):
                value=json.loads(row[0])
                if (value.get('reply_language','auto')!=reply_language or value.get('kind')!=kind
                        or value.get('actor')!=actor or value.get('revision')!=revision):continue
                if kind=='followup' and value.get('kind')==kind and value.get('revision')==revision and value.get('status')=='complete':
                    return value,False
                if _job_live(value) and value['status'] in ('queued','running'):
                    return value,False
            identifier='rw_'+uuid.uuid4().hex
            value={'id':identifier,'draft_id':draft_id,'revision':revision,'actor':actor,'kind':kind,'reply_language':reply_language,
                   'status':'queued','stage':'等待起草','created':time.time(),'boot':BOOT,'pid':os.getpid()}
            db.execute('INSERT INTO rewrites VALUES (?,?,?,?)',(identifier,self.mailbox,draft_id,json.dumps(value)))
        return value,True

    def job(self, identifier):
        with self.db() as db:
            r=db.execute('SELECT value FROM rewrites WHERE mailbox=? AND id=?',(self.mailbox,identifier)).fetchone()
        if not r:return None
        value=json.loads(r[0])
        if not _job_live(value) and value['status'] in ('queued','running'):
            value.update(status='failed',stage='服务已重启，请重试；原草稿未改动。')
        return value

    def retire_followup(self,identifier,did):
        return self.refresh_followup(identifier,did,None)

    def refresh_followup(self,identifier,did,draft):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT value FROM rewrites WHERE mailbox=? AND id=?',(self.mailbox,identifier)).fetchone()
            if not row:return False
            data=json.loads(row[0])
            if data.get('kind')!='followup' or data.get('status')!='complete' or data['result']['draft']['id']!=did:return False
            if draft is None:data.update(status='missing',result=None)
            else:data.update(result={'draft':draft})
            db.execute('UPDATE rewrites SET value=? WHERE mailbox=? AND id=?',
                       (json.dumps(data,ensure_ascii=False),self.mailbox,identifier))
            return True

    def update_job(self, identifier, **values):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT value FROM rewrites WHERE mailbox=? AND id=?',(self.mailbox,identifier)).fetchone()
            value=json.loads(row[0]);value.update(values,updated=time.time())
            db.execute('UPDATE rewrites SET value=? WHERE id=?',(json.dumps(value,ensure_ascii=False),identifier))


_CHANNEL = re.compile(
    r'(?:\b(?:purchased?|bought|ordered|backed|pledged)(?:\s+(?:it|mine|this|the|my|our|your|an?|campaign|device|unit|product|machine|speaker|ikarao|break|shell|[xs]0?[123])){0,6}'
    r'\s+(?:from|on|via|through|during|at|directly from)\s+(?:the\s+|your\s+|a[ \t]+(?=physical\b))?'
    r'|\b(?:purchase|purchasing|sales)\s*(?:channel|platform)\s*[:：]?\s*'
    r'|(?:购买渠道|购买平台|购买自|购于)\s*[:：]?\s*'
    r'|\b(?:a |an |early |original ){0,3}backer\s+(?:of|on|through|in)\s+(?:the\s+)?)'
    r'((?:(?:https?://)?(?:www\.)?ikarao\.com)(?=[/?#\s,;!)]|\.(?=\s|$)|$)'
    r'|Amazon|Shopify|Walmart|Costco|Ikarao(?:[ \t]+(?:Store|(?:official[ \t]+)?website))?|official[ \t]+website|Indie?gogo|亚马逊|沃尔玛|官方独立站|独立站|官网|线下|实体店|offline|physical[ \t]+(?:retail[ \t]+)?store)(?![a-z0-9_-])',re.I)
# A marketplace label must be adjacent to its actual order ID. Neither a
# standalone ID nor a separate mention of Amazon identifies the channel.
_AMAZON_ORDER = re.compile(
    r'\b(Amazon)(?:\.com)?[ \t\xa0]+order\b(?:[ \t\xa0]*(?:number|no\.?|id))?'
    r'(?:[ \t\xa0]+is\b)?[:：#＃ \t\xa0]*(?:\r?\n[ \t\xa0]*)?'
    r'(?P<order>\b\d{3}-\d{7}-\d{7}\b)',re.I)
_CUSTOMER_PHONE = re.compile(
    r'(?:\b(?:phone|telephone|mobile|cell)(?:\s+(?:phone|number|no\.?))*|\btel|联系电话|手机号码?|电话)'
    r'\s*(?:[:：]|\bis\b)\s*(\+?[\d(][\d .()\-]{5,}\d)',re.I)


_PHONE_VALUE=r'(\+?[\d(][\d \t.\-()‐‑–]{5,27}\d)(?![\w-])'
_CALLBACK=re.compile(r'(?:\b(?:call|reach|contact|phone|text)\s+(?:me|us)(?:\s+(?:back|directly))?(?:\s+(?:at|on))?'
                     r'|\b(?:my|our)\s+(?:callback|call[- ]?back|mobile|cell|contact|phone)\s+number(?:\s+is)?'
                     r'|(?:请)?(?:致电我|打给我|联系我|给我回电)(?:的号码是|的电话是)?)[\t :：]*'+_PHONE_VALUE,re.I)
_RECIPIENT=re.compile(r"\b(?:recipient|consignee|ship to|deliver to|(?:shipping|delivery) address|my (?:son|daughter|friend|wife|husband)(?:['’]s)? (?:address|details|phone|number))\b|收件人|收货人|送货地址",re.I)
_ORDER_ID=re.compile(r'\b\d{3}-\d{7}-\d{7}\b|\bIKA\d{3,12}\b',re.I)
_ORDER_HEADER=re.compile(r'\border(?:\s+(?:return\s+request|confirmation|number|no\.?|id))?[\t #＃:：-]*'
                         r'(?:IKA\d{3,12}|\d{3}-\d{7}-\d{7})\b|订单(?:号|编号)?[\t #＃:：-]*(?:IKA\d{3,12}|\d{3}-\d{7}-\d{7})\b',re.I)


def consult_order_header(subject,body):
    ids={m[0].upper() for m in _ORDER_ID.finditer(subject)}
    if len(ids)!=1 or not _ORDER_HEADER.search(subject):
        return ''
    if re.search(r"(?i)\b(?:(?:different|another|unrelated|wrong) (?:order|purchase|device)|new (?:topic|question)|not (?:my|our) order)\b|另一(?:个订单|单)|新问题|并非我的订单",body):
        return ''
    authored_ids={m[0].upper() for m in _ORDER_ID.finditer(body)}
    return subject if not authored_ids or authored_ids==ids else ''


def _customer_contact(text,match):
    if not 7<=len(re.sub(r'\D','',match[1]))<=15 or _ORDER_ID.fullmatch(match[1]):
        return False
    prefix=text[text.rfind('\n',0,match.start())+1:match.start()].strip()
    if prefix.startswith('>'):return False
    if match.re is _CALLBACK:
        return not re.search(r"(?i)\b(?:do not|don['’]t|never|cannot|can['’]t|unable to)\s*$|不要$",prefix)
    # Address forms often leave a blank line between the recipient and telephone.
    preceding=text[max(0,match.start()-400):match.start()]
    block='\n'.join(preceding.splitlines()[-8:])
    if _RECIPIENT.search(block) and not re.search(r'(?i)\b(?:my|our|my personal)\s*$',prefix):
        return False
    if not prefix:
        previous=text[max(0,match.start()-120):match.start()].rstrip().split('\n')[-1].strip()
        if re.search(r'(?i)^(?:(?:amazon|ikarao|shopify) )?(?:support|merchant|seller|customer (?:service|support)|contact us|hotline|客服|商家)[:： ]*$',previous):return False
    prefix=re.split(r'[.!?。！？;；]',prefix)[-1].strip()
    if re.search(r'(?i)\b(?:support|customer service|merchant|seller|store|contact us|hotline|office|fax|carrier|amazon|shopify|ikarao|service|company)\b|商家|客服|卖家',prefix):
        return False
    return not prefix or bool(re.search(r'(?i)\b(?:my|our|contact|personal|customer|buyer|shipping)\s*$',prefix)
                              or re.search(r'(?:^|[.,;，。；:：])\s*$',prefix)
                              or re.search(r'(?:我的|本人|联系)$',prefix))


def _order_token(text,m):
    # An order-looking identifier after a serial or shipping label is not an order.
    return not re.search(r'(?i)(?:\b(?:serial(?:\s*(?:number|no\.?))?|s\s*/?\s*n|tracking(?:\s*number)?|backer|phone|mac)|序列号|运单号|支持者)'
                         r'[\s#:=：-]*(?:is\s*)?$',text[max(0,m.start()-65):m.start()])


def extract_candidates(view, *, limit=100):
    """Conservative facts with message and (when unambiguous) order provenance."""
    result=[];seen=set()
    patterns={
        'order_number':_ORDER_ID,
        'serial_number':r'(?:serial\s*(?:number|no\.?|#)?|\bS\s*/?\s*N|序列[号號])\s*[:：#]?\s*(?:is\s+)?([A-Z0-9][A-Z0-9-]{4,50})',
        'phone':_CUSTOMER_PHONE,
        'address':r'(?:shipping\s*address|delivery\s*address|address)\s*[:：]\s*([^\n]{8,250})',
        'name':r'(?:full\s*name|customer\s*name)\s*[:：]\s*([^\n]{2,100})',
        'channel':_CHANNEL,
        'product':r'\b(?:Shell\s*S[123]|Break\s*X[12]|X2A|Sparkle\s*K1|Sense\s*(?:500|Sub)|TurnUp|Prism\s*L1|MICBOX\s*PRO|M(?:27|29B?|36)|K(?:10|30|50|70|90))\b'}
    turns=[t for t in view.get('turns',[]) if not t.get('is_support') and t.get('role')!='support']
    for t in turns:
        from app.mail_display import split_quoted_content
        from app.email_parser import customer_evidence_body
        body=customer_evidence_body(t.get('body',''))
        forwarded=body.find('[Customer-provided forwarded receipt;')
        text=body+'\n'+(t.get('subject') or t.get('profile_order_subject') or '')
        order_matches=[m for m in _ORDER_ID.finditer(text) if _order_token(text,m)]
        if 'profile_order_subject' in t:
            order_matches=[m for m in order_matches if m.start()<len(body) or t['profile_order_subject']]
        order_values={m.group().upper() for m in order_matches}
        model_matches=list(re.finditer(patterns['product'],body,re.I))
        # An English word after “S/N” (e.g. “S/N attached”) is not a label
        # value. A deliberate identifier or label delimiter can support an all-letter SN.
        from app.profile_records import serial_placeholder
        from app.sn_device import TOKEN, matches as serial_tokens
        serial_matches=[m for m in re.finditer(patterns['serial_number'],text,re.I)
                        if not re.fullmatch(r'(?i)(?:version|firmware|device|bluetooth|serial|model|address|network|software|hardware|system|build|[a-f0-9]{2}(?:-[a-f0-9]{2}){5})',m[1])
                        and not re.match(r'[.:]\d',text[m.end(1):])
                        and not TOKEN.fullmatch(m[1]) and not serial_placeholder(m[1]) and (any(ch.isdigit() for ch in m[1]) or '-' in m[1]
                        or m[1].isupper() or re.search(r'[:：#]',text[m.start():m.start(1)]))]
        serial_matches.extend(serial_tokens(text,complete=True))
        serial_matches.sort(key=lambda match:match.start())
        correction=bool(re.search(r'\b(?:correction|correct (?:serial|s\s*/?\s*n)|previous.{0,30}(?:wrong|incorrect)|only (?:have )?one (?:unit|device))\b|更正|纠正|之前.{0,8}(?:错|不对)|只有一台',body,re.I))
        additional=not correction and (bool(re.search(r'\b(?:second|another|additional|two|three|[2-9])\b.{0,35}\b(?:unit|device|speaker|microphone|Shell|Break)\b|\b(?:first|second|another|additional)\s+(?:unit|device)\b|第二台|另一台|两台|三台',body,re.I)) or len(serial_matches)>1 and len({m.group().casefold() for m in model_matches})>1)
        for field,pattern in patterns.items():
            # A carried-over subject can name a different device from the order
            # or SN in today's body. Consultation handles title-only products.
            if field=='serial_number':matches=serial_matches
            elif field=='order_number':matches=order_matches
            elif field=='channel':matches=sorted([*pattern.finditer(body),*_AMAZON_ORDER.finditer(body)],key=lambda m:m.start())
            elif field=='phone':matches=sorted([*pattern.finditer(body),*_CALLBACK.finditer(body)],key=lambda m:m.start())
            else:matches=re.finditer(pattern,body if field=='product' else text,re.I)
            for m in matches:
                is_forwarded=forwarded>=0 and forwarded<=m.start()<len(body)
                if is_forwarded and field in {'name','phone','address'}:continue
                value=(m.group(1) if m.lastindex else m.group()).strip()
                if field=='order_number':value=value.upper()
                if field=='phone' and (t.get('profile_file') or not _customer_contact(body,m)):continue
                if field=='channel':
                    # A possible future purchase or someone else's example is not this customer's channel.
                    prefix=body[max(0,m.start()-96):m.start()]
                    if re.search(r"(?i)\b(?:never|not|didn't|didn’t|don't|did you|if (?:i|we|you)|where (?:can|to)|how to|"
                                 r"want to|plan to|thinking of|(?:can|could|should|would|may|will|did|do)\s+(?:i|we|you)|"
                                 r"i (?:might|may|will|should|could)|(?:my|our|a) (?:friend|neighbor|colleague|coworker)|"
                                 r"another (?:person|customer)|he|she|they)\s*$",prefix):continue
                    if m.re is _AMAZON_ORDER and re.search(
                        r"(?i)\b(?:not|isn't|isn’t|example|sample|unrelated|someone else[’']s|another customer[’']s|"
                        r"(?:my |our )?(?:friend|neighbor|colleague)[’']s|your|their|his|her)(?:\s+(?:my|our|an?|the))?[:\s]*$",prefix):continue
                    # A possible seller is not a statement of purchase. Keep the
                    # uncertainty scoped to this clause, not an earlier order.
                    clause = re.split(r'[.;!?\n。！？；]', prefix)[-1]
                    if re.search(r"(?i)\b(?:not (?:quite )?sure|unsure|uncertain|maybe|perhaps|"
                                 r"(?:can't|cannot|don.t|can.t) (?:remember|recall)|whether)\b"
                                 r"|不(?:确定|记得)|记不清", clause):
                        continue
                    if re.match(r'(?i)[ \t]+(?:or|或者|或)[ \t]*(?:from |on )?'
                                r'(?:Amazon|Shopify|Walmart|Ikarao|亚马逊|独立站|沃尔玛|线下)\b',body[m.end():]):
                        continue
                    if re.fullmatch(r'(?i)(?:https?://)?(?:www\.)?ikarao\.com',value):
                        value='ikarao.com'
                    if value.casefold() in {'ikarao store','ikarao.com','ikarao website','ikarao official website'}:
                        marketplace=re.match(r'[ \t]+(?:on|at|via)[ \t]+(Amazon|Walmart|Shopify)\b',body[m.end():],re.I)
                        if marketplace:value=marketplace[1]
                    if value.casefold()=='amazon':value='Amazon'
                    if value.casefold() in {'indigogo','indiegogo'}:value='Indiegogo'
                line_start=text.rfind('\n',0,m.start())+1;line_end=text.find('\n',m.start());line_end=len(text) if line_end<0 else line_end
                line=text[line_start:line_end]
                comparison=bool(re.search(r'\b(?:vs\.?|versus|compar\w*|consider\w*|thinking of|looking at|which|difference)\b|对比|比较|考虑|打算|哪个|区别',line,re.I))
                owns=bool(re.search(r'\b(?:my|our|I (?:have|own|bought|purchased)|we (?:have|own|bought|purchased))\b|我的|我买|已购买|我有',line,re.I)) and not comparison
                product_role='comparison' if comparison else 'customer_device' if owns else 'contextual'
                same_line_serials=[s.group(1).strip() for s in serial_matches if line_start<=s.start()<line_end]
                device_serial=(m.group(1).strip() if field=='serial_number' else same_line_serials[0] if len(same_line_serials)==1 else serial_matches[0].group(1).strip() if len(serial_matches)==1 else '')
                order=''
                if field=='order_number':order=value.upper()
                elif m.re is _AMAZON_ORDER:order=m['order']
                elif len(order_values)==1:order=next(iter(order_values))
                elif len(order_values)>1:
                    # Only associate a field with an order in a distinct line
                    # block. A list of two orders on one line remains ambiguous.
                    preceding=[o for o in order_matches if o.start()<=m.start()]
                    if preceding and m.start()<len(body):
                        nearest=preceding[-1];start=text.rfind('\n',0,nearest.start())+1
                        end=text.find('\n',nearest.start());end=len(text) if end<0 else end
                        if sum(start<=o.start()<end for o in order_matches)==1:order=nearest.group().upper()
                key=(t.get('id',''),t.get('profile_file',''),t.get('profile_file_index'),field,value.lower(),order)
                if key in seen:continue
                seen.add(key)
                result.append({'field':field,'value':value,'message_id':t.get('id',''),
                               'thread_id':view.get('thread_id',''),'date':t.get('date',''),'status':'待确认',
                               **({'purchase_order':order} if order else {}),
                               **({'explicit_order_channel':True} if m.re is _AMAZON_ORDER else {}),
                               **({'contact_role':'callback'} if m.re is _CALLBACK else {}),
                               'method':'customer_subject' if field in ('serial_number','order_number') and m.start()>len(body) else 'forwarded_receipt' if is_forwarded else 'attachment_ocr' if t.get('profile_file') else 'customer_mail',
                               'verification':'customer_provided',
                               **({'product_role':product_role} if field=='product' else {}),
                               **({'device_serial':device_serial} if device_serial else {}),
                               'device_relation':'correction' if correction else 'additional' if additional else 'unspecified',
                               **({'attachment_index':t['profile_file_index']} if t.get('profile_file_index') is not None else {}),
                               **({'attachment':t['profile_file']} if t.get('profile_file') else {})})
                if t.get('profile_file') and t.get('profile_reading_status')=='read':result[-1]['reading_status']='read'
                if t.get('profile_file'):result[-1]['reading_reliability']=t.get('profile_reading_reliability','needs_review')
    return result if limit is None else result[:limit]
