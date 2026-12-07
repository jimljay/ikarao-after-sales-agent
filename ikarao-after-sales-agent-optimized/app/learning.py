"""Mailbox-scoped, reviewed strategies. Never store example mail or generated prose."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from app.support_plan import _STEPS

STRATEGIES = {
    'reuse_evidence': ('复用已提供的有效资料，只追问影响下一步的缺失信息。', '避免重复索取客户已提供的有效资料。'),
    'cover_goals': ('分别回应每个未解决的诉求，说明下一步。', '避免只回答其中一个诉求或将部分恢复写成全部解决。'),
    'verify_first': ('区分客户陈述、已核实记录和待人工核对事项。', '避免把未核实信息写成处理结果或承诺。'),
    'acknowledge': ('简短回应客户本轮的具体困难，再说明可行的下一步。', '避免沿用旧情绪或重复已经完成的排查。'),
}
WEIGHTS = dict(resolution=30, intent=20, rounds=15, accuracy=15, emotion=10, edit=5, tone=5)
VERSION = 'quality-v1'
MIN_GROUPS = 10
MAX_AGE = 180 * 86400


class LearningError(Exception):
    def __init__(self, code, detail):
        self.code, self.detail = code, detail
        super().__init__(detail)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def location(settings):
    history = os.getenv('REVIEW_DB_PATH') or settings.operations_db_path
    return Path(history).with_name('support-learning.db')


def measure(outcome, metrics, edit_ratio, critical):
    values = {**metrics, 'resolution': {'resolved': 1, 'partial': .5, 'unresolved': 0}.get(outcome),
              'edit': None if edit_ratio is None else 1 - edit_ratio}
    known = {key: v for key, v in values.items() if v is not None}
    coverage = sum(WEIGHTS[k] for k in known)
    score = round(100 * sum(WEIGHTS[k] * v for k, v in known.items()) / coverage, 2) if coverage else None
    if critical:
        rating = 'needs_improvement'
    elif outcome == 'unknown' or coverage < 80 or any(k not in known for k in ('accuracy', 'intent')):
        rating = 'unknown'
    elif outcome == 'unresolved' or not known['accuracy'] or not known['intent'] or score < 65:
        rating = 'needs_improvement'
    elif outcome == 'resolved' and score >= 85:
        rating = 'excellent'
    else:
        rating = 'average'
    return dict(coverage=coverage, score=score if rating != 'unknown' else None,
                rating=rating, scoring_version=VERSION)


def guidance(record):
    key = record['strategy_id']
    return STRATEGIES[key][record['kind'] == 'avoid']


def cohort(row):
    return '|'.join(str(row.get(k) or '') for k in
                    ('intent', 'emotion', 'priority', 'model', 'rules_version', 'kind', 'scoring_version'))


def adjustments(records):
    """One observation per anonymous customer and strategy. No holdout fitting."""
    groups = defaultdict(lambda: defaultdict(dict))
    for r in records:
        if (r['split'] != 'development' or not r['model'] or not r['rules_version']
                or not r['emotion'] or not r['priority'] or r['score'] is None):
            continue
        groups[cohort(r)][r['strategy_id']].setdefault(r['group'], r['score'])
    result = {}
    for name, by_strategy in groups.items():
        means = {k: sum(v.values()) / len(v) for k, v in by_strategy.items() if len(v) >= MIN_GROUPS}
        if len(means) < 2:
            continue
        baseline = sum(means.values()) / len(means)
        direction = -1 if name.split('|')[-2] == 'avoid' else 1
        result[name] = {k: round(max(-.05, min(.05, direction * (v-baseline)/100)), 4)
                        for k, v in means.items()}
    return result


class LearningStore:
    def __init__(self, settings):
        self.path = location(settings)
        self.scope = digest(settings.support_email.strip().lower())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cases(
                  scope TEXT, id TEXT, thread TEXT, draft TEXT, goal INTEGER, status TEXT,
                  intent TEXT, updated REAL, data TEXT, PRIMARY KEY(scope,id),
                  UNIQUE(scope,thread,draft,goal));
                CREATE INDEX IF NOT EXISTS lookup ON cases(scope,status,intent,updated);
                CREATE TABLE IF NOT EXISTS events(
                  scope TEXT, id TEXT, actor TEXT, action TEXT, created REAL, data TEXT);
                CREATE TABLE IF NOT EXISTS rankings(
                  scope TEXT, version INTEGER, data TEXT, PRIMARY KEY(scope,version));
                CREATE TABLE IF NOT EXISTS config(scope TEXT PRIMARY KEY, salt TEXT, active INTEGER);
            """)
            db.execute('INSERT OR IGNORE INTO config VALUES (?,?,0)', (self.scope, uuid.uuid4().hex))
            self.salt = db.execute('SELECT salt FROM config WHERE scope=?', (self.scope,)).fetchone()[0]
        os.chmod(self.path, 0o600)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def _audit(self, db, identifier, actor, action, data):
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?)',
                   (self.scope, identifier, actor, action, time.time(), json.dumps(data)))

    def _write(self, db, row, actor, action):
        row.update(revision=row['revision']+1, updated_at=time.time())
        db.execute('INSERT OR REPLACE INTO cases VALUES (?,?,?,?,?,?,?,?,?)',
                   (self.scope, row['id'], row['thread_id'], row['draft_id'], row['goal'],
                    row['status'], row['intent'], row['updated_at'], json.dumps(row)))
        self._audit(db, row['id'], actor, action, row)
        return self.public(row)

    @staticmethod
    def public(row):
        return {k: v for k, v in row.items() if k not in ('group', 'split')} | {'guidance': guidance(row)}

    def feedback(self, data, evidence, actor):
        metrics = data['metrics']
        intent = data.get('intent') or evidence.pop('original_intent', '') or 'general'
        evidence.pop('original_intent', None)
        if intent not in _STEPS:
            raise LearningError(422, '请使用支持的诉求分类。')
        grade = measure(data['outcome'], metrics, evidence['edit_ratio'], data['critical_error'])
        strategy = data.get('strategy_id') or next((s for k, s in (
            ('accuracy','verify_first'), ('intent','cover_goals'), ('rounds','reuse_evidence'),
            ('emotion','acknowledge'), ('tone','acknowledge')) if metrics.get(k) is False), 'cover_goals')
        if strategy not in STRATEGIES:
            raise LearningError(422, '请选择已定义的脱敏策略。')
        tid, did, goal = data['thread_id'], data['draft_id'], data['goal']
        with self.db(True) as db:
            old = db.execute('SELECT data FROM cases WHERE scope=? AND thread=? AND draft=? AND goal=?',
                             (self.scope, tid, did, goal)).fetchone()
            previous = json.loads(old[0]) if old else {}
            if (data.get('revision') or 0) != previous.get('revision', 0):
                raise LearningError(409, '评价已变化，请刷新后再提交。')
            if previous.get('critical_error') and not data['critical_error']:
                raise LearningError(409, '严重错误记录不得作为学习来源。')
            row = {**data, **evidence, **grade, 'id': previous.get('id') or uuid.uuid4().hex,
                   'revision': previous.get('revision', 0), 'intent': intent, 'status': 'pending',
                   'kind': 'avoid' if grade['rating']=='needs_improvement' else 'positive',
                   'strategy_id': strategy, 'created_at': previous.get('created_at', time.time())}
            return self._write(db, row, actor, 'feedback')

    def review(self, identifier, action, revision, strategy, actor):
        with self.db(True) as db:
            found = db.execute('SELECT data FROM cases WHERE scope=? AND id=?', (self.scope, identifier)).fetchone()
            if not found:
                raise LearningError(404, '找不到当前邮箱的评价。')
            row = json.loads(found[0])
            if row['revision'] != revision or row['status'] != ('approved' if action=='revoke' else 'pending'):
                raise LearningError(409, '评价版本或状态已变化。')
            if action == 'approve':
                if (row['critical_error'] or row['rating'] not in ('excellent', 'needs_improvement')
                        or row['outcome']=='unknown' or row['intent'] in ('general','safety','resolved')):
                    raise LearningError(422, '仅可审批证据充分且无严重错误的优秀或避错策略。')
                if strategy is not None:
                    if strategy not in STRATEGIES:
                        raise LearningError(422, '策略无效。')
                    row['strategy_id'] = strategy
            row['status'] = {'approve':'approved','reject':'rejected','revoke':'revoked'}[action]
            return self._write(db, row, actor, action)

    def records(self, status, offset, limit, thread_id, draft_id):
        where = 'scope=?'
        params = [self.scope]
        for k, v in [('status', status if status != 'all' else ''), ('thread',thread_id), ('draft',draft_id)]:
            if v:
                where += ' AND '+k+'=?'
                params.append(v)
        with self.db() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM cases WHERE '+where, params).fetchone()[0]
            records = [self.public(json.loads(r[0])) for r in db.execute(
                'SELECT data FROM cases WHERE '+where+' ORDER BY updated DESC,id LIMIT ? OFFSET ?', (*params,limit,offset))]
        return dict(total=total, records=records, offset=offset, limit=limit)

    def _version(self, db):
        return db.execute('SELECT active FROM config WHERE scope=?', (self.scope,)).fetchone()[0]

    def summary(self, admin):
        counts = dict.fromkeys(('pending','approved','rejected','revoked','excellent','average',
                                'needs_improvement','unknown','resolved','total'),0)
        with self.db() as db:
            db.execute('BEGIN')
            for status, rating, outcome, n in db.execute(
                    """SELECT status,json_extract(data,'$.rating'),json_extract(data,'$.outcome'),count(*)
                       FROM cases WHERE scope=? GROUP BY 1,2,3""",(self.scope,)):
                counts['total'] += n
                counts[status] += n
                if rating != 'unknown':
                    counts[rating] += n
                if outcome in ('unknown','resolved'):
                    counts[outcome] += n
            active = self._version(db)
            versions = [0]+[r[0] for r in db.execute('SELECT version FROM rankings WHERE scope=? ORDER BY version',(self.scope,))]
        known = counts['total'] - counts['unknown']
        return dict(**counts, can_review=admin, known=known, resolved_rate=counts['resolved']/known if known else None,
                    ranking_version=active, ranking_versions=versions,
                    strategies=[dict(id=k,label=v[0]) for k,v in STRATEGIES.items()])

    def ranking(self, action, version, target, actor):
        with self.db(True) as db:
            if version != self._version(db):
                raise LearningError(409, '排序版本已变化。')
            if action == 'publish':
                data = adjustments(json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM cases WHERE scope=? AND status='approved' AND updated>? ORDER BY updated DESC",
                    (self.scope, time.time()-MAX_AGE)))
                if not data:
                    raise LearningError(422, '缺少同类、同版本且已审批的独立开发样本。')
                target = db.execute('SELECT coalesce(max(version),0)+1 FROM rankings WHERE scope=?',(self.scope,)).fetchone()[0]
                db.execute('INSERT INTO rankings VALUES(?,?,?)',(self.scope,target,json.dumps(data)))
            elif target is None or (target != 0 and not db.execute(
                    'SELECT 1 FROM rankings WHERE scope=? AND version=?',(self.scope,target)).fetchone()):
                raise LearningError(422, '找不到目标版本。')
            db.execute('UPDATE config SET active=? WHERE scope=?',(target,self.scope))
            self._audit(db, 'ranking', actor, action, dict(previous=version, active=target))
        return self.summary(True)


def split_for(group):
    # Same grouping as the offline evaluator. Runtime images contain only app/.
    return 'holdout' if int(digest('support-v1/'+group)[:16],16) % 5 == 0 else 'development'


def retrieve(settings, plan, rules_version):
    """No DB creation on the hot path. Only controlled strategy IDs become prose."""
    from app.support_retrieval import retrieve_cases
    path = location(settings)
    if (settings.state_backend != 'sqlite' or not path.is_file() or plan['priority'] == 5
            or plan['intent'] in ('general','safety','resolved')):
        return [], 0
    scope = digest(settings.support_email.strip().lower())
    query = dict(scope=scope, intent=plan['intent'], emotion=plan['current_emotion'],
                 priority=plan['priority'], rules_version=rules_version)
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.15)
    try:
        db.execute('BEGIN')
        cfg = db.execute('SELECT active FROM config WHERE scope=?',(scope,)).fetchone()
        if not cfg:
            return [], 0
        version = cfg[0]
        scores = json.loads(db.execute('SELECT data FROM rankings WHERE scope=? AND version=?',
                                       (scope,version)).fetchone()[0]) if version else {}
        candidates, matching = {}, {}
        now = time.time()
        for (encoded,) in db.execute("""SELECT data FROM cases WHERE scope=? AND status='approved'
                    AND intent=? AND updated>? ORDER BY updated DESC LIMIT 256""",
                    (scope,plan['intent'],now-MAX_AGE)):
            r = json.loads(encoded)
            if (r['critical_error'] or r['outcome']=='unknown' or r['rating'] not in ('excellent','needs_improvement')
                    or r['status']!='approved' or r['intent']!=plan['intent'] or r['strategy_id'] not in STRATEGIES
                    or r['scoring_version']!=VERSION or r['updated_at']+MAX_AGE <= now
                    or r['rules_version'] and r['rules_version']!=rules_version
                    or r['emotion'] and r['emotion']!=query['emotion']
                    or r['priority'] and abs(r['priority']-query['priority'])>1):
                continue
            positive = r['rating']=='excellent'
            key = 'guidance' if positive else 'avoid'
            if r['kind'] != ('positive' if positive else 'avoid'):
                continue
            row = dict(id=r['id'], version=r['revision'], scope=scope, status='approved',
                       redacted=True, active=True, expires_at=r['updated_at']+MAX_AGE,
                       intent=r['intent'], priority=r['priority'], emotion=r['emotion'],
                       rules_version=r['rules_version'], kind='excellent' if positive else 'failure')
            row[key] = guidance(r)
            candidates[row['id']] = row
            if r['priority'] == query['priority'] and r['emotion'] == query['emotion']:
                matching[row['id']] = r
        # Published weights are immutable. Withdrawal or expiry can reduce
        # support below the minimum; fall back to unadjusted relevance.
        if scores:
            supported = adjustments(matching.values())
            for identifier, r in matching.items():
                key = cohort(r)
                if r['strategy_id'] in supported.get(key,{}):
                    candidates[identifier]['rank_adjustment'] = max(-.05,min(.05,
                        scores.get(key,{}).get(r['strategy_id'],0)))
        db.commit()
        hits = retrieve_cases(query, [dict(r) for r in candidates.values()], limit=3)
        # Revalidate after potentially slow retrieval. Never accept injected text,
        # cross-scope rows or an approval revoked while the lookup was running.
        selected = []
        for hit in hits[:3]:
            row = candidates.get(hit.get('id'))
            if not row or hit.get('version')!=row['version'] or hit.get('kind')!=row['kind']:
                continue
            valid = db.execute("""SELECT 1 FROM cases WHERE scope=? AND id=? AND status='approved'
                               AND updated>? AND json_extract(data,'$.revision')=?""",
                               (scope,row['id'],time.time()-MAX_AGE,row['version'])).fetchone()
            if valid:
                selected.append({k:row[k] for k in ('id','version','kind','guidance','avoid') if k in row})
        return selected, version
    finally:
        db.close()
