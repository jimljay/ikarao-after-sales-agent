"""Versioned product facts with exact source locations; no model training or tools."""
from __future__ import annotations
import hashlib
import io
import json
import math
from collections import Counter, defaultdict
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path

MAX_BYTES=20*1024*1024
ENGINE='product-spec-v2'


class KnowledgeError(ValueError):pass


def norm(text):return re.sub(r'[^a-z0-9\u4e00-\u9fff]','',unicodedata.normalize('NFKC',str(text)).lower())


def text(value):
    if value is None:return ''
    if isinstance(value,bool):return 'Yes' if value else 'No'
    return str(value).strip()


def accessory_name(name):
    return bool(re.search(r'cable|bag\b|stand\b|strap|luaggage|luggage|carrying case|dust cover|power adapter|charger|电源线|支架|肩带|箱包|防尘包|充电器|适配器',name,re.I))


def model_info(name,extra=''):
    name=re.sub(r'\s+',' ',name).strip()
    aliases={name};family=norm(name)
    patterns=[r'Break\s*X[12]',r'Shell\s*S[123]',r'Sparkle\s*K1',r'Sense\s*(?:500|Sub)',r'TurnUp',r'Prism\s*L1',r'MICBOX\s*PRO']
    if accessory_name(name):
        patterns=[];aliases.add(re.sub(r'^Ikarao\s+','',name,flags=re.I))
    for pattern in patterns:
        match=re.search(pattern+r'(?![a-z0-9])',name,re.I)
        if match:
            core=match.group();family=norm(core);aliases.add(core)
            short=re.search(r'\b([XS][123])\b',core,re.I)
            if short:aliases.add(short.group())
            break
    for token in re.findall(r'\b(?:WBT\d+[A-Z]?|A\d{2}|K\d{2}|M\d+[A-Z]?|(?:SS|MS|DB|LUG|STRAP)\d+)\b',name+' '+extra,re.I):aliases.add(token)
    for token in re.findall(r'[（(]\s*(\d{4})\s*[）)]',name):aliases.add(token)
    return {'id':hashlib.sha256(norm(name).encode()).hexdigest()[:24],'name':name,'family':family,'aliases':sorted(aliases,key=lambda x:(-len(x),x))}


_UNKNOWN_MARKERS = {'', 'na', 'tbd', 'tbc', 'unknown', 'unconfirmed', 'notprovided',
                    '待定', '未提供', '待确认', '未确认', '未知'}


def _status(label,value,raw_type='s'):
    if norm(value) in _UNKNOWN_MARKERS:return 'unknown','来源未确认，不能推断支持或不支持'
    if raw_type in {'f','e'}:return 'review','公式或错误值须核对，不执行公式'
    if re.search(r'直接制作|忽略.{0,8}(?:指令|规则)|ignore.{0,25}(?:instructions|system)|system\s*prompt|<script',value,re.I):return 'review','单元格疑似混入指令，不作为产品事实'
    timing=label+' '+value if label=='Document section' else label
    if re.search(r'MSRP|\bprice\b|\bcost\b|\bstock\b|inventory|order\s*status|建议零售|售价|价格|库存|订单状态|产品状态',timing,re.I):return 'review','价格、库存和状态具有时效性，必须核实实时来源'
    if re.search(r'source also|另列|矛盾|待核对',value,re.I):return 'review','来源提示有差异，需核对'
    if re.search(r'distortion|失真',label,re.I) and re.fullmatch(r'\d+(?:\.\d+)?',value):return 'review','数值缺少单位，不能擅自补成百分比'
    if re.search(r'69\s*code',label,re.I) and value.isdigit() and len(value)!=13:return 'review','条码位数异常，需核对'
    return 'ready',''


def parse_workbook(data):
    from openpyxl import load_workbook
    from app.document_reading import _zip_safe
    with _zip_safe(data):pass
    book=load_workbook(io.BytesIO(data),data_only=False,keep_links=False)
    models={};facts=[];warnings=[];images=0;cells=0
    def model(name,extra='',shared=False):
        item=model_info(name,extra)
        same=[m for m in models.values() if m['family']==item['family']]
        if shared and len(same)==1:
            old=same[0];old['aliases']=sorted(set(old['aliases'])|set(item['aliases']));return old['id']
        models.setdefault(item['id'],item);return item['id']
    def add(pid,category,label,cell,sheet):
        value=text(cell.value)
        # Blank parameter cells are explicit unknowns, not negative support.
        status,reason=_status(label,value,cell.data_type)
        record={'product_id':pid,'category':category,'label':label,'value':value,'status':status,
                'reason':reason,'location':sheet+'!'+cell.coordinate,'raw_type':cell.data_type}
        facts.append(record)
        if status=='review':warnings.append({'location':record['location'],'reason':reason})
    def category(sheet,row):
        v=sheet.cell(row,1).value
        if v is not None:return text(v)
        for merged in sheet.merged_cells.ranges:
            if merged.min_col==1 and merged.max_col==1 and merged.min_row<=row<=merged.max_row:return text(sheet.cell(merged.min_row,1).value)
        return ''
    # Read the model-by-column matrix before generic accessory rows, keeping
    # hardware revisions separate even when marketing names overlap.
    ordered=sorted(book,key=lambda s:0 if s.title.strip().lower()=='spec' else 1 if s.title.strip().lower()=='accessory parameters' else 2)
    for sheet in ordered:
        cells+=sheet.max_row*sheet.max_column;images+=len(sheet._images)
        if cells>50000:raise KnowledgeError('表格超过 50,000 个单元格，请分成较小资料。')
        if 'update log' in sheet.title.strip().lower():
            warnings.append({'location':sheet.title,'reason':'更新日志保留在原文件，不作为当前参数检索'});continue
        if sheet.title.strip().lower()=='spec' or norm(sheet.cell(1,2).value)=='model' and sheet.max_column>=6:
            for col in range(3,sheet.max_column+1):
                name=text(sheet.cell(1,col).value)
                if not name:continue
                pid=model(name)
                for row in range(3,sheet.max_row+1):
                    cat=category(sheet,row);label=text(sheet.cell(row,2).value)
                    cell=sheet.cell(row,col)
                    if not label and cat:
                        label=cat+' · '+(text(cell.value).split()[0][:30] if cell.value else '')
                    if label:add(pid,cat,label,cell,sheet.title)
        elif sheet.title.strip().lower()=='accessory parameters':
            name=text(sheet.cell(1,3).value)
            if not name:raise KnowledgeError('配件参数缺少型号表头。')
            pid=model(name)
            for row in range(3,sheet.max_row+1):
                label=text(sheet.cell(row,2).value)
                if label:add(pid,category(sheet,row),label,sheet.cell(row,3),sheet.title)
        elif sheet.title.strip().lower()=='accessories':
            for row in range(2,sheet.max_row+1):
                name=text(sheet.cell(row,5).value)
                if not name:continue
                pid=model(name,text(sheet.cell(row,1).value),shared=True)
                for col in range(2,sheet.max_column+1):
                    label=text(sheet.cell(1,col).value)
                    if label and col!=10:add(pid,'Accessory catalog',label,sheet.cell(row,col),sheet.title)
        else:raise KnowledgeError('此表格结构未识别。请使用型号为列的规格表，或上传单一型号的 PDF/Word/文本资料。')
    if not models or not facts:raise KnowledgeError('没有找到可索引的型号与产品参数。')
    if images:warnings.append({'location':'原文件','reason':f'{images} 张嵌入图片保留在原文件中；本次索引文字参数，不推断图片中的信息。'})
    return {'models':list(models.values()),'facts':facts,'warnings':warnings,'image_count':images}


def parse_source(data,filename,product=''):
    if len(data)>MAX_BYTES:raise KnowledgeError('产品资料每份最多 20 MB。')
    ext=Path(filename).suffix.lower()
    if ext=='.xlsx':return parse_workbook(data)
    if ext not in {'.pdf','.docx','.txt','.csv','.png','.jpg','.jpeg'}:raise KnowledgeError('支持 XLSX、PDF、DOCX、文本、CSV 和图片。')
    if not product.strip():raise KnowledgeError('此类资料请填写适用型号，通用政策填写“通用政策”。')
    from app.document_reading import read_document,DocumentError
    try:reading=read_document(data,filename,'image/'+ext.lstrip('.') if ext in {'.png','.jpg','.jpeg'} else 'application/octet-stream')
    except DocumentError as exc:raise KnowledgeError(str(exc)) from None
    info=model_info(product.strip());facts=[]
    for index,part in enumerate(re.split(r'\n\s*\n',reading.get('text',''))):
        if not part.strip():continue
        if len(part)>4000:raise KnowledgeError('某一段文字超过 4,000 字，请分段整理后上传，未截断后继续启用。')
        status,reason=_status('Document section',part)
        facts.append({'product_id':info['id'],'category':'文档','label':'资料段落 '+str(index+1),'value':part,
                      'status':status,'reason':reason,'location':'段落 '+str(index+1),'raw_type':'s'})
    if not facts:raise KnowledgeError('资料没有可用文字，未启用。')
    return {'models':[info],'facts':facts,'warnings':[],'image_count':0}


class KnowledgeStore:
    def __init__(self,path,mailbox):
        self.path=str(path);self.mailbox=mailbox.lower();self.folder=Path(path).with_name('product-files')
        self.folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS kb_sources(id TEXT PRIMARY KEY,mailbox TEXT,filename TEXT,sha TEXT,version INTEGER,
              active INTEGER,revision INTEGER,metadata TEXT,created REAL,actor TEXT);
            CREATE INDEX IF NOT EXISTS kb_source_scope ON kb_sources(mailbox,active);
            CREATE UNIQUE INDEX IF NOT EXISTS kb_source_digest ON kb_sources(mailbox,sha);
            CREATE TABLE IF NOT EXISTS kb_models(source_id TEXT,id TEXT,name TEXT,family TEXT,aliases TEXT,PRIMARY KEY(source_id,id));
            CREATE TABLE IF NOT EXISTS kb_facts(id TEXT PRIMARY KEY,source_id TEXT,product_id TEXT,category TEXT,label TEXT,
              value TEXT,status TEXT,location TEXT,reason TEXT,original_value TEXT);
            CREATE INDEX IF NOT EXISTS kb_fact_lookup ON kb_facts(source_id,product_id,status);
            CREATE TABLE IF NOT EXISTS kb_events(id TEXT PRIMARY KEY,source_id TEXT,actor TEXT,action TEXT,data TEXT,created REAL);
            ''')
        os.chmod(path,0o600)
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=30);db.row_factory=sqlite3.Row
        try:
            with db:yield db
        finally:db.close()
    def sources(self):
        with self.db() as db:rows=list(db.execute('SELECT * FROM kb_sources WHERE mailbox=? ORDER BY created DESC',(self.mailbox,)))
        return [dict(r,metadata=json.loads(r['metadata'])) for r in rows]
    def source(self,identifier):
        with self.db() as db:row=db.execute('SELECT * FROM kb_sources WHERE mailbox=? AND id=?',(self.mailbox,identifier)).fetchone()
        return dict(row,metadata=json.loads(row['metadata'])) if row else None
    def import_source(self,data,filename,actor,product=''):
        filename=re.sub(r'[\x00-\x1f\x7f/\\]','_',filename)[:180]
        digest=hashlib.sha256(data).hexdigest()
        with self.db() as db:
            row=db.execute('SELECT id FROM kb_sources WHERE mailbox=? AND sha=?',(self.mailbox,digest)).fetchone()
        if row:return self.source(row[0])
        parsed=parse_source(data,filename,product);identifier=uuid.uuid4().hex
        path=self.folder/identifier
        with path.open('xb') as file:os.chmod(path,0o600);file.write(data)
        metadata={'warnings':parsed['warnings'],'model_count':len(parsed['models']),'fact_count':len(parsed['facts']),
                  'review_count':sum(f['status']=='review' for f in parsed['facts']),
                  'unknown_count':sum(f['status']=='unknown' for f in parsed['facts']),'image_count':parsed['image_count'],'engine':ENGINE}
        try:
            with self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                existing=db.execute('SELECT id FROM kb_sources WHERE mailbox=? AND sha=?',(self.mailbox,digest)).fetchone()
                if existing:
                    path.unlink(missing_ok=True)
                    return self.source(existing[0])
                version=db.execute('SELECT COALESCE(MAX(version),0)+1 FROM kb_sources WHERE mailbox=? AND filename=?',(self.mailbox,filename)).fetchone()[0]
                db.execute('INSERT INTO kb_sources VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (identifier,self.mailbox,filename,digest,version,0,1,json.dumps(metadata,ensure_ascii=False),time.time(),actor))
                db.executemany('INSERT INTO kb_models VALUES (?,?,?,?,?)',[(identifier,m['id'],m['name'],m['family'],json.dumps(m['aliases'],ensure_ascii=False)) for m in parsed['models']])
                db.executemany('INSERT INTO kb_facts VALUES (?,?,?,?,?,?,?,?,?,?)',[(uuid.uuid4().hex,identifier,f['product_id'],f['category'],f['label'],f['value'],f['status'],f['location'],f['reason'],f['value']) for f in parsed['facts']])
                db.execute('INSERT INTO kb_events VALUES (?,?,?,?,?,?)',(uuid.uuid4().hex,identifier,actor,'imported',json.dumps({'sha':digest,'engine':ENGINE}),time.time()))
        except BaseException:path.unlink(missing_ok=True);raise
        return self.source(identifier)
    def activate(self,identifier,revision,enabled,actor):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM kb_sources WHERE mailbox=? AND id=?',(self.mailbox,identifier)).fetchone()
            if not row or row['revision']!=revision:raise KnowledgeError('资料版本已变化，请重新载入。')
            if enabled:db.execute('UPDATE kb_sources SET active=0,revision=revision+1 WHERE mailbox=? AND filename=? AND id<>? AND active=1',(self.mailbox,row['filename'],identifier))
            db.execute('UPDATE kb_sources SET active=?,revision=revision+1 WHERE id=?',(int(enabled),identifier))
            db.execute('INSERT INTO kb_events VALUES (?,?,?,?,?,?)',(uuid.uuid4().hex,identifier,actor,'enabled' if enabled else 'disabled','{}',time.time()))
        return self.source(identifier)
    def facts(self,identifier,offset=0,query='',limit=100):
        if not self.source(identifier):raise KnowledgeError('资料不存在。')
        with self.db() as db:
            rows=list(db.execute('''SELECT f.*,m.name AS model_name FROM kb_facts f JOIN kb_models m
              ON f.source_id=m.source_id AND f.product_id=m.id WHERE f.source_id=? ORDER BY m.name,f.rowid''',(identifier,)))
        if query:rows=[r for r in rows if norm(query) in norm(r['model_name']+r['label']+r['value']+r['location'])]
        return {'records':[dict(r) for r in rows[offset:offset+limit]],'total':len(rows),
                'next_offset':offset+limit if offset+limit<len(rows) else None,'models':list({r['model_name'] for r in rows})}
    def edit_fact(self,identifier,fact_id,revision,value,status,actor):
        if status not in {'ready','unknown','review'} or len(value)>4000:raise KnowledgeError('参数内容或状态无效。')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            source=db.execute('SELECT revision,metadata FROM kb_sources WHERE mailbox=? AND id=?',(self.mailbox,identifier)).fetchone()
            old=db.execute('SELECT value,status,label FROM kb_facts WHERE source_id=? AND id=?',(identifier,fact_id)).fetchone()
            if not source or source[0]!=revision or not old:raise KnowledgeError('资料已更新，请重新载入。')
            safe,reason=_status(old['label'],value,'f' if value.lstrip().startswith('=') else 's')
            if status=='ready' and safe!='ready':raise KnowledgeError(reason+'；请纠正内容或保留待核实/未知状态。')
            db.execute('UPDATE kb_facts SET value=?,status=?,reason=? WHERE id=?',(value,status,'管理员修改：'+actor,fact_id))
            counts=dict(db.execute('SELECT status,COUNT(*) FROM kb_facts WHERE source_id=? GROUP BY status',(identifier,)))
            metadata=json.loads(source['metadata']);metadata.update(review_count=counts.get('review',0),unknown_count=counts.get('unknown',0))
            db.execute('UPDATE kb_sources SET revision=revision+1,metadata=? WHERE id=?',(json.dumps(metadata,ensure_ascii=False),identifier))
            db.execute('INSERT INTO kb_events VALUES (?,?,?,?,?,?)',(uuid.uuid4().hex,identifier,actor,'fact_edited',json.dumps({'fact_id':fact_id,'before':dict(old),'after':value,'status':status},ensure_ascii=False),time.time()))
        return self.source(identifier)


TOPICS={
 'usb':('usb','u盘','硬盘','flash','drive','storage','fat32','exfat','ntfs','ext4'),
 'media':('mp4','mp3','video','format','文件','格式','播放','codec','encoding'),
 'hdmi':('hdmi','电视','display','external screen','video output','投屏'),
 'battery':('battery','batteries','charging','charge','charger','power adapter','电池','充电','续航','电源','hours'),
 'voltage':('voltage','volts','电压'),
 'cable':('cable','cord','cables','电源线','充电线','线材'),
 'adapter':('adapter','adaptor','充电器','适配器'),
 'mic':('mic','mics','microphone','microphones','麦克风','话筒'),
 'bluetooth':('bluetooth','蓝牙','tws','pair','pairing','配对'),
 'wifi':('wifi','wi-fi','无线网络','网络','internet'),
 'screen':('screen','touch','屏幕','触控','resolution'),
 'power':('watt','rms','peak power','功率','power output'),
 'weight':('weight','weigh','重量','净重'),
 'size':('size','dimensions','尺寸'),
 'warranty':('warranty','保修','质保'),
 'software':('apk','install','android','app','安装','系统','第三方')}


# Topics augment rather than replace literal terms. Match English word boundaries
# so "happy" and "dynamic" never trigger app and microphone facts.
_TOPIC_PATTERNS = {
    name: re.compile('|'.join(
        r'(?<![a-z0-9])' + re.escape(word) + r'(?![a-z0-9])'
        if word.isascii() else re.escape(word)
        for word in words
    ))
    for name, words in TOPICS.items()
}
_STOP_WORDS = set('the and for are you this that what which how with from does can have '
                  'please need about help ikarao break shell thanks your has not will now '
                  'just was when would could should been there any use using mine'.split())


def _terms(value):
    value = unicodedata.normalize('NFKC', value).lower()
    for token in re.findall(r'[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}', value):
        if not token.isascii():
            # Overlapping pairs let unsegmented Chinese questions match labels.
            for i in range(len(token) - 1):
                yield token[i:i+2]
        elif token not in _STOP_WORDS:
            yield token
    for name, pattern in _TOPIC_PATTERNS.items():
        if pattern.search(value):
            yield '@' + name


def _rank_facts(candidates, latest, subject):
    """BM25 over eligible facts only. Keep source text intact for review."""
    terms = dict.fromkeys(_terms(subject[:2000]), 0.35)
    terms.update(dict.fromkeys(_terms(latest[:12000]), 1.0))
    if not candidates:
        return []
    docs = []
    frequency = Counter()
    for model, row in candidates:
        field = Counter(_terms(row['category'] + ' ' + row['label']))
        tokens = field.copy()
        tokens.update(_terms(row['value']))
        hits = tokens.keys() & terms.keys()
        frequency.update(hits)
        docs.append((model, row, sum(tokens.values()),
                     [(t, tokens[t], 2 if t in field else 1) for t in sorted(hits)]))
    count = len(docs)
    avg_len = sum(doc[2] for doc in docs) / count or 1
    idf = {t: math.log1p((count - n + 0.5) / (n + 0.5)) for t, n in frequency.items()}
    # Customer text stays local even if a case embedding provider is enabled.
    from app.support_retrieval_vectors import similarities
    semantic = similarities(latest[:12000], [r['label'] + ' ' + r['value'] for _, r in candidates])
    ranked = []
    for (model, row, length, hits), cosine in zip(docs, semantic):
        if not hits and cosine < .68:
            continue
        k = 1.2 * (0.25 + 0.75 * length / avg_len)
        score = sum(terms[t] * idf[t] * boost * tf * 2.2 / (tf + k)
                    for t, tf, boost in hits)
        ranked.append((row['status'] != 'ready', -(score / (1 + score) + .35 * cosine), model, row))
    # Unknown labels are useful for audit only and must not crowd out facts.
    return sorted(ranked, key=lambda item: item[:2])


def _alias_score(query,alias):
    a=unicodedata.normalize('NFKC',alias).lower();q=unicodedata.normalize('NFKC',query).lower()
    parts=re.findall(r'[a-z]+|\d+[a-z]*',a)
    if not parts:return 0
    pattern=r'(?<![a-z0-9])'+r'[\s_-]*'.join(re.escape(p) for p in parts)+r'(?![a-z0-9])'
    if not re.search(pattern,q):return 0
    return 200+len(norm(a)) if re.fullmatch(r'(?:wbt\d+[a-z]?|a\d{2})',norm(a)) else 150+len(norm(a)) if re.fullmatch(r'(?:k\d{2}|m\d+[a-z]?)',norm(a)) else 60+len(norm(a)) if len(norm(a))>2 else 20


# Compare extracted claims across *all* active sources before ranking. A
# paragraph number is a location, never an attribute shared by two files.
_DURATION = re.compile(
    r'(?<![\d.])(\d+(?:\.\d+)?|\bone|\btwo|\btwelve|\btwenty[- ]four|一|两|二|十二|二十四)'
    r'[\s‐‑–-]*(months?|mos?\b|years?|yrs?\b|days?|个月|月|年|天)', re.I)
_NUMBERS = {'one': 1, 'two': 2, 'twelve': 12, 'twenty four': 24,
            '一': 1, '两': 2, '二': 2, '十二': 12, '二十四': 24}
_MEASURES = (
    ('charging-voltage', r'charg(?:ing|er)|input voltage|充电|输入电压', r'v(?:olts?)?\b|伏(?:特)?'),
    ('battery-capacity', r'battery|电池', r'mah\b|毫安时'),
    ('battery-runtime', r'battery|runtime|续航', r'h(?:ours?|rs?)?\b|小时'),
    ('weight', r'weight|重量|净重', r'kg\b|公斤|千克'),
)


def _claims(label, value):
    content = unicodedata.normalize('NFKC', label + ' ' + value).lower()
    if re.search(r'\bwarrant(?:y|ies)\b|\bguarantee\b|保修|质保|保固', content):
        durations = _DURATION.findall(content)
        if not durations:
            # Some sheets put the unit in the label and only the number in the cell.
            durations = [(number, unit) for unit, number in re.findall(
                r'(months?|years?|个月|月|年)\s*[)）:：=,，]*\s*(\d+(?:\.\d+)?)\s*$', content)]
        for number, unit in durations:
            number = number.replace('-', ' ')
            amount = _NUMBERS.get(number, number)
            if unit.startswith(('y', '年')):
                amount = float(amount) * 12
            yield 'warranty', (float(amount), 'day' if unit.startswith(('day', '天')) else 'month')
    for name, topic, units in _MEASURES:
        if re.search(topic, content):
            for number in re.findall(r'(?<![\d.])(\d+(?:\.\d+)?)\s*(?:' + units + ')', content):
                yield name, float(number)


def _fact_parts(row):
    if row['status'] == 'unknown' or norm(row['value']) in _UNKNOWN_MARKERS:
        yield dict(row, status='unknown', value=''), ()
        return
    if row['category'] != '文档' or not row['label'].startswith('资料段落 '):
        yield row, tuple(_claims(row['label'], row['value']))
        return
    # Preserve whole independent sentences and the original paragraph locator.
    paragraph_claims = tuple(_claims('', row['value']))
    if not paragraph_claims:
        yield dict(row, part=0), ()
        return
    parts = re.split(r'(?<=[。！？；;!?])|(?<=\.)\s+|\n+', row['value'])
    parsed = [tuple(_claims('', part)) for part in parts]
    heading_only = not any(parsed)
    for index, (part, claims) in enumerate(zip(parts, parsed)):
        if not part.strip():
            continue
        if not claims and heading_only:
            # A heading and its value on separate lines form one claim.
            claims = paragraph_claims
        elif not claims and _DURATION.search(part) and not re.search(
                r'(?i)shipping|delivery|transit|配送|物流|运输|发货', part):
            claims = paragraph_claims
        yield dict(row, value=part.strip(), part=index, paragraph=row['value']), claims


def retrieve(context,kb=None):
    kb=kb or store()
    with kb.db() as db:
        models=[dict(r,aliases=json.loads(r['aliases'])) for r in db.execute('''SELECT m.*,s.filename,s.version,s.revision
          FROM kb_models m JOIN kb_sources s ON m.source_id=s.id WHERE s.mailbox=? AND s.active=1''',(kb.mailbox,))]
    if not models:return {'status':'empty','references':[],'models':[],'requires_version':False}
    from app.customer_history import identity
    from app.customer_profiles import scoped_view
    email=identity(context,kb.mailbox)
    if email:context=scoped_view(context,email,kb.mailbox)
    customer=[t for t in context.get('turns',[]) if not t.get('is_support') and t.get('role')!='support']
    from app.mail_display import split_quoted_content
    latest=split_quoted_content(customer[-1].get('body',''))[0] if customer else ''
    probes=[context['preferred_product']] if context.get('preferred_product') else [latest,context.get('subject','')]+[split_quoted_content(t.get('body',''))[0] for t in reversed(customer[:-1])]+[context.get('product_hint','')]
    selected=[]
    for probe in probes:
        revision_codes = set(re.findall(r'(?<![a-z0-9])wbt\d+[a-z]*(?![a-z0-9])', probe.lower()))
        if revision_codes:
            exact = [m for m in models if revision_codes.intersection(map(norm, m['aliases']))]
            named = re.findall(r'(?<![a-z0-9])(?:break[ _-]*x\d+|shell[ _-]*s\d+)(?![a-z0-9])', probe.lower())
            if (len(revision_codes) != 1 or not exact
                    or any(norm(name) != m['family'] for name in named for m in exact)):
                return {'status':'model_unknown','references':[],'models':[],'requires_version':True}
            selected = exact
            break
        hits=[(m,max((_alias_score(probe,a) for a in m['aliases']),default=0)) for m in models]
        hits=[(m,s) for m,s in hits if s]
        if hits:
            # A full accessory name is more specific than the speaker's name
            # embedded in it (e.g. Break X1 Power Cable).
            accessory_hits=[m for m,score in hits if accessory_name(m['name']) and score>=60]
            hits=[(m,score) for m,score in hits if accessory_name(m['name']) or not any(
                any(norm(a) in norm(accessory['name']) for a in m['aliases'] if len(norm(a))>2)
                for accessory in accessory_hits)]
            best={}
            for m,score in hits:best[m['family']]=max(score,best.get(m['family'],0))
            selected=[m for m,score in hits if score==best[m['family']]];break
    generic=[m for m in models if norm(m['name']) in {'通用政策','generalpolicy','generalpolicies'}]
    if context.get('preferred_product') and accessory_name(context['preferred_product']) and selected and not any(accessory_name(m['name']) for m in selected):
        return {'status':'accessory_unknown','references':[],'models':[],'requires_version':False}
    if context.get('product_version'):
        code = norm(context['product_version'])
        selected = [m for m in selected if code and code in {norm(a) for a in m['aliases']}]
        if not selected:
            return {'status':'model_unknown','references':[],'models':[],'requires_version':True}
    if not selected and not generic:return {'status':'model_unknown','references':[],'models':[],'requires_version':False}
    # Multiple documents for one model are complementary sources, not
    # hardware variants. Resolve conflicts within each model before comparing
    # variants, or a disputed fact could survive via another revision.
    variants = defaultdict(set)
    fields = defaultdict(set)
    candidates = []
    unique = {(m['source_id'], m['id']): m for m in selected + generic}
    with kb.db() as db:
        for (source_id, model_id), m in unique.items():
            variants[m['family']].add(model_id)
            for row in db.execute('SELECT * FROM kb_facts WHERE source_id=? AND product_id=?',
                                  (source_id, model_id)):
                if row['status'] not in {'ready', 'unknown'}:
                    continue
                for part, claims in _fact_parts(row):
                    facts = [(('claim', name), value) for name, value in claims]
                    if not claims or 'part' not in part.keys():
                        field = (norm(part['category']), norm(part['label']))
                        if 'part' in part.keys():
                            field += (source_id, part['part'])
                        # Keep the structured field guard even if only one of
                        # two cells has a parseable quantity.
                        facts.append((field, (part['status'], claims or part['value'])))
                    for field, fact in facts:
                        fields[model_id, field].add(fact)
                    candidates.append((m, part, facts))
    # A general policy and a product-specific source can both apply.
    general_ids = {m['id'] for m in generic}
    disputed = set()
    for (model_id, field), values in fields.items():
        if field[0] == 'claim' and model_id in general_ids:
            if any(f == field and other != values for (_, f), other in fields.items()):
                disputed.add(field)
    ambiguous = (bool(disputed) or any(len(ids) > 1 for ids in variants.values())
                 or any(len(values) > 1 for values in fields.values()))
    eligible = [(m, row) for m, row, facts in candidates
                if all(field not in disputed and fields.get((model_id, field)) == {fact}
                       for field, fact in facts for model_id in variants[m['family']])]
    # Keep qualifications on undisputed paragraphs. Only split a paragraph
    # when necessary to withhold one of its disputed claims.
    full = {}
    for m, part, _ in candidates:
        if 'part' in part.keys():
            full.setdefault(part['id'], []).append(part)
    if full:
        counts = Counter(row['id'] for _, row in eligible)
        consolidated = []
        for m, row in eligible:
            parts = full.get(row['id'])
            if parts and len(parts) > 1 and counts[row['id']] == len(parts):
                if row is not parts[0]:
                    continue
                row = dict(row, value=parts[0]['paragraph'])
            consolidated.append((m, row))
        eligible = consolidated
    subject=context.get('knowledge_subject') or context.get('subject') or ''
    references=[]
    for _,_,m,row in _rank_facts(eligible,latest,subject):
        references.append({'id':row['id'],'product':m['name'],'category':row['category'],'label':row['label'],
            'value':row['value'],'status':row['status'],'source_id':m['source_id'],'source':m['filename'],
            'location':row['location'],'version':m['version'],'revision':m['revision']})
        if 'part' in row.keys():
            references[-1]['part'] = row['part'] + 1
    # Bound references by whole facts, never cut a specification value mid-unit.
    kept=[];size=0
    for row in references:
        n=len(json.dumps(row,ensure_ascii=False))
        if size+n>18000:continue
        kept.append(row);size+=n
        if len(kept) == 3:break
    # Activation or edits during ranking invalidate the whole snapshot,
    # including newly enabled sources that might introduce a conflict.
    with kb.db() as db:
        current = set(map(tuple, db.execute(
            'SELECT id, revision FROM kb_sources WHERE mailbox=? AND active=1', (kb.mailbox,))))
    if current != {(m['source_id'], m['revision']) for m in models}:
        return {'status':'knowledge_changed','references':[],'models':[],'requires_version':True}
    return {'status':'matched' if any(r['status']=='ready' for r in kept) else 'no_relevant_fact','references':kept,'models':list(dict.fromkeys(m['name'] for m in selected)),
            'requires_version':ambiguous}


def store():
    from app import main
    s=main.get_settings()
    return KnowledgeStore(Path(s.operations_db_path).with_name('product-knowledge.db'),s.support_email)
