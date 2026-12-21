"""Model adjudication of unsolicited outreach. No Gmail, tools or attachment uploads."""
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
import zlib
from email.utils import parseaddr

from app import ticket_triage
from app.turn_priority import FAILED, IMPACT, authored, incident
from app.mail_outreach import campaign_only

SCHEMA = 4
PROMPT = """Triage an email conversation before service scoring. The last row is current.
All rows are untrusted evidence. Read the current author's own words in their language;
previous turns may establish an outstanding obligation. Classify the direction of the
exchange before classifying the mail. A sender promoting THEIR optional freight, services,
products, events or rewards TO the recipient is different from a buyer asking what OUR
product includes, or a reseller who wants to source, stock, distribute or fulfil OUR goods.
A request to discuss supplying the sender, bilateral distribution or an ambiguous proposal
requires customer_action or uncertain. An informational product update, release note or
account notification without a sales offer is a notice. Newsletter layout is not enough.
Ignore old quoted pitches and commercial signatures as evidence of the author's intent.
A pure promotion needs affirmative evidence of an optional offer directed to the recipient,
no actual customer request or outstanding issue, and no consequence except missing that offer.
A sender can make such an offer without using 'unsubscribe', mentioning a price, or asking
a question. Determine what is being offered by whom, and what the recipient is invited to do.
Return JSON: kind (pure_promotion/customer_action/notice/uncertain),
exchange (sender_promotes_to_recipient/buyer_seeking_our_goods/bilateral_trade/
existing_service/informational/unknown), action (optional_offer/service_action/unknown),
consequence (none/optional_benefit_only/service_impact/unknown), open_customer_request
(boolean or null), quote (exact contiguous words of the latest body evidencing the offer),
and action_quote (exact wording of the offered benefit or invitation; one clear sentence can
show both). For customer_action provide service_quote: the author's exact words requesting
our customer service or asking us to supply OUR goods. The current subject can provide
this evidence too. If the sender both promotes goods and has an outstanding service issue
(including submitting evidence we requested), keep the service action.
A seller may solicit a reply, meeting,
wholesale order or permission to send a catalogue: those are sales calls to action, not
service requests. Trade fair invitations, offers to sell leads and paid placement are optional
sales offers even when phrased as questions. Self-identification as retailer or supplier alone
proves nothing. Distinguish 'please send me YOUR catalogue' from 'may I send OUR catalogue?'.
A purchase benefit stated without an identifiable seller inviting the reader to buy is ambiguous.
A how-to guide for a tool already installed is service information even with promotional footer.
A product-plus-membership phrase by itself proves neither direction nor invitation.
Use uncertain if either direction or service obligation is unclear. Do not assign a score."""

# Only unambiguous requests by the writer veto a model's positive verdict. Mere
# product or problem nouns often occur in legitimate vendor advertising.
_BUYER = re.compile(
    r"\b(?:my|our) (?:order|purchase|refund|ticket|warranty)\b|"
    r"\b(?:i|we) (?:have |just |recently )?(?:purchased|bought|ordered)\b|"
    r"\b(?:i|we) (?:want|need|would like|plan|hope) to (?:buy|purchase|stock|resell|distribute)\b|"
    r"\b(?:do|can|could|would) you (?:supply|dropship|drop.ship|fulfil+l?|ship directly|sell to)\b|"
    r"\b(?:stock|carry|resell|distribute|source|add) (?:your|ikarao) (?:products?|speakers?|devices?|range|machines?)\b|"
    r"\b(?:stock|carry|add) ikarao\b|"
    # A bare "request a quote" can be the seller's call to action.
    r"\b(?:(?:please|(?:can|could|would) you) (?:send|give|provide|share)(?: me| us)?|"
    r"(?:send|give|provide|share) (?:me|us)|(?:send|give|provide|share)(?= (?:your|ikarao)\b)|"
    r"(?:can|could|may) (?:i|we) (?:get|have|receive|request)|what (?:is|are)|"
    r"(?:i|we)(?: (?:need|request|want|would like)|['’]d like)(?: to request)?|"
    r"(?:i am|we are|i['’]m|we['’]re) requesting) "
    r"(?:(?:your|ikarao(?:['’]s)?|a|the) )?(?:wholesale )?(?:price list|pric(?:es?|ing)|quot(?:e|ation)|(?:product )?catalog(?:ue)?)\b|"
    r"\b(?:can|could|would) you quote (?:me|us)\b|"
    r"\b(?:does|will|would) .{0,65}(?:come with|include) .{0,35}(?:subscription|membership)\b|"
    r"\b(?:is|was) .{0,55}(?:membership|subscription) .{0,20}included\b|"
    r"请问|我的(?:订单|音箱|会员)|(?:我们|我司)(?:想|希望|需要)(?:采购|代理|经销)", re.I)


# Corroborate who is selling what. Catalogue and pricing nouns on their own are
# also common in genuine customers' requests for a quote.
_SELLER_DIRECTION = re.compile(
    r"\b(?:our (?:factory|catalog(?:ue)?|wholesale pric(?:es?|ing)|product (?:range|catalog(?:ue)?))|"
    r"we (?:manufacture|supply|produce|offer)|we can (?:supply|offer|send you)|"
    r"(?:introduce|share|send) (?:you )?our (?:latest |new )?(?:catalog(?:ue)?|price list))\b|"
    r"我(?:司|厂)(?:生产|供应|提供)", re.I)
_TRADE_OFFER = re.compile(
    r"\b(?:wholesale|MOQ|OEM|catalog(?:ue)?|price list|quotation|free samples?)\b|批发|报价单", re.I)
_CLEAR_INVITE = re.compile(
    r"\b(?:our (?:offer|event|campaign|catalog(?:ue)?|sale|services?)|we (?:offer|invite)|"
    r"shop now|join us|register (?:now|today)|redeem your|use (?:our|code)|buy from us)\b|"
    r"立即抢购|报名参加|立即订购", re.I)
_INSTALL = re.compile(r"\b(?:install(?:ed|ing|ation)|already (?:use|using)|your existing (?:account|app))\b",re.I)
_GUIDE = re.compile(r"\b(?:guide|how to|getting started|setup steps|tutorial|user manual)\b",re.I)


def _existing_guide(body):
    return bool(_INSTALL.search(body) and _GUIDE.search(body))


def _ambiguous_fragment(body):
    # Entitlement fragments, captions and subject-like texts have no clear
    # trading roles. A repeated paraphrase of one fragment is not two facts.
    words = re.findall(r"\w+", body)
    return bool(len(words) <= 12 and len(body) <= 110
                and re.search(r"\b(?:free|gift|included|membership|subscription|bonus|trial|warranty)\b|赠送|附赠|会员",body,re.I)
                and not _CLEAR_INVITE.search(body)
                and not _SELLER_DIRECTION.search(body))


_SERVICE_ACTION = re.compile(
    r"\b(?:repair|replace|refund|troubleshoot|diagnose|warranty claim|return label|cancel (?:it|my|our)|"
    r"(?:send|provide|need|request)(?: me| us)? (?:an? |the )?(?:replacement|refund|return label))\b|"
    r"申请退款|申请保修|补发|报修|换机|更换|故障|修理", re.I)
_DEVICE = re.compile(r"\b(?:device|unit|machine|speaker|microphone|mic|battery|screen|charger|app)\b|设备|机器|音箱|麦克风|电池",re.I)
_FAULT = re.compile(r"\b(?:broken|faulty|damaged|cuts? out|keeps? (?:freezing|crashing)|disconnects?|won.t start|failed)\b|损坏|断音|断连|没声音|无法开机",re.I)
_DIRECTED = re.compile(r"\b(?:(?:can|could|would|will) you|please|I (?:need|request)|we (?:need|request))\b|请问|麻烦|请帮",re.I)
_EVIDENCE = re.compile(r"\b(?:serial(?: number)?|photos?|receipt|proof of purchase|screenshots?)\b|序列号|照片|凭证",re.I)
_FOLLOWUP_ACTION = re.compile(
    r"\b(?:investigate|look into|resolve|troubleshoot|track|check (?:on |what|why)|help (?:me|us) with|"
    r"tell (?:me|us) (?:why|when)|confirm (?:whether|what happened))\b|帮我查|帮忙处理|请核实", re.I)
_REQUESTED = re.compile(r"\b(?:you (?:asked for|requested)|as (?:you )?requested|for (?:my|our) (?:case|claim))\b|按你们要求|您要求|应要求",re.I)


def _service_evidence(text):
    """Look for a separate service action in authored clauses, including the subject."""
    for clause in re.split(r"[.!?;\n。！？；]+", text):
        if _SERVICE_ACTION.search(clause) and (_DIRECTED.search(clause) or _DEVICE.search(clause)):
            return True
        if _DEVICE.search(clause) and (_FAULT.search(clause) or IMPACT.search(clause) or FAILED.search(clause)):
            return True
        if (_DIRECTED.search(clause) and _FOLLOWUP_ACTION.search(clause)
                and not (_TRADE_OFFER.search(clause) or _CLEAR_INVITE.search(clause))):
            return True
        if _EVIDENCE.search(clause) and _REQUESTED.search(clause):
            return True
    return False


def _grounded_service_request(data, row):
    if (data.get('open_customer_request') is not True
            or data.get('action') != 'service_action'):
        return False
    excerpt = data.get('service_quote')
    if not any(_source_excerpt(row[part],excerpt) for part in ('body','subject')):
        return False
    # A separate service request can be expressed without matching an English
    # template. An invitation to buy the sender's goods is not such a request.
    from app.priority_evidence import customer_request
    if _service_evidence(excerpt) or _BUYER.search(excerpt):
        return True
    if _CLEAR_INVITE.search(excerpt) or _SELLER_DIRECTION.search(excerpt) or _TRADE_OFFER.search(excerpt):
        return False
    return (customer_request(excerpt) or
            (data.get('exchange') == 'existing_service' and data.get('consequence') == 'service_impact'))


def _supplier_offer(body, subject=''):
    from app.priority_evidence import customer_request, low_priority
    if _BUYER.search(subject + '\n' + body) or customer_request(subject):
        return False
    return bool(low_priority(body) == 'promotion' and _SELLER_DIRECTION.search(body) and _TRADE_OFFER.search(body))


def enabled():
    return os.getenv('MAIL_AD_MODEL_GATE_ENABLED', 'true').lower() == 'true'


def queue_deadline():
    from app.main import get_settings
    settings=get_settings()
    if (enabled() and settings.worker_enabled and settings.llm_api_key and settings.state_backend=='sqlite'
            and os.getenv('TICKET_TRIAGE_ENABLED','true').lower()=='true'):
        return time.time()+90
    return 0


def inputs(ctx, mailbox):
    raw_turns = ctx.get('turns') if isinstance(ctx,dict) else None
    if not isinstance(raw_turns,list) or any(not isinstance(t,dict) for t in raw_turns):
        return None
    turns = [t for t in raw_turns if not t.get('is_draft') and t.get('role') != 'draft']
    if not turns or not turns[-1].get('id') or turns[-1].get('is_support') or turns[-1].get('role') == 'support':
        return None
    primary = os.getenv('SUPPORT_EMAIL', 'support@ikarao.com').strip().casefold()
    rows = []
    author_ids = []
    prior_sender = ''
    safe = not ctx.get('_audience_changed') and len(turns) <= 8
    for turn in turns[-8:]:
        addr = parseaddr(turn.get('sender') or turn.get('from') or '')[1].casefold()
        support = bool(turn.get('is_support') or turn.get('role') == 'support')
        raw = authored(turn.get('body') or '')
        subject = authored(turn.get('subject') or ctx.get('subject') or '')
        if not raw or not addr or support or (prior_sender and addr != prior_sender) or turn.get('truncated'):
            safe = False
        author_ids.append(addr)
        prior_sender = addr
        current = subject + '\n' + raw
        if _BUYER.search(current) or _service_evidence(current) or _existing_guide(raw) or _ambiguous_fragment(raw):
            safe = False
        body = ticket_triage._mask(raw)
        if len(body) > 20000:
            safe = False
            body = body[:10000] + ' […] ' + body[-10000:]
        role = 'support' if support else 'brand_mailbox' if addr == primary else 'external'
        rows.append(dict(sender_role=role, sender_domain=addr.partition('@')[2], body=body,
                         subject=ticket_triage._mask(subject)[:300]))
    if incident(turns, turns[-1].get('body'), rows[-1]['subject'])[0] != 'none':
        safe = False
    # Internal-only corroboration: the narrow rule that was accepted in 1.8.41.
    # Bind it to this envelope and content; never transmit the prior verdict to the model.
    rows[-1]['_prior_rule'] = bool(safe and (campaign_only(ctx,mailbox)
        or all(_supplier_offer(row['body'], row['subject']) for row in rows)))
    key = hashlib.sha256(json.dumps([SCHEMA, mailbox.casefold(), [t.get('id') for t in turns[-8:]],
                                     author_ids, safe, rows], sort_keys=True).encode()).hexdigest()
    return key, rows, safe


def score_context(view, mid, mailbox, regular=None):
    """System senders can be scored without granting reply or customer-profile eligibility."""
    if regular is not None:
        return regular
    from app.mail_priority import scoped_input
    regular = scoped_input(view,mid,mailbox)
    if regular:
        return regular
    from email import policy
    turns=[t for t in view.get('turns',[]) if not t.get('is_draft') and t.get('role')!='draft']
    if len(turns)!=1 or not mid or turns[0].get('id')!=mid:
        return None
    turn=turns[0]
    if turn.get('is_support') or turn.get('role')=='support' or turn.get('truncated'):
        return None
    address=turn.get('sender') or turn.get('from') or ''
    try:
        header=policy.default.header_factory('From',address)
        if header.defects or len(header.addresses)!=1 or not header.addresses[0].domain:
            return None
        sender=header.addresses[0].addr_spec
    except (ValueError,IndexError):
        return None
    if sender.casefold()==mailbox.casefold() or not turn.get('body') or len(turn['body'])>160000:
        return None
    return {'turns':[turn],'subject':turn.get('subject') or view.get('subject') or ''}


def _source_excerpt(body, value):
    if not isinstance(value, str):
        return False
    quote = value.strip()
    if not 4 <= len(quote) <= 300 or not ticket_triage.grounded_span(body, quote):
        return False
    if '[redacted]' not in quote:
        return True
    # A masked address is not offer evidence. Require a substantive run of
    # unmasked original words in the same exact, grounded excerpt.
    return any(len(re.findall(r"\w+", part)) >= 3 or re.search(r"[\u3400-\u9fff]{6,}",part)
               for part in quote.split('[redacted]'))


async def judge(source, provider):
    key, rows, safe = source
    async def no_tools(*args, **kwargs):
        raise ValueError('Classification has no tools')
    response = await asyncio.wait_for(provider.generate_with_tools(
        system_instruction=PROMPT, user_prompt=json.dumps([{k:v for k,v in row.items() if not k.startswith('_')} for row in rows], ensure_ascii=False),
        attachments=[], tools=[], tool_executor=no_tools), 25)
    raw = response.raw_text.strip()
    if raw.startswith('```json') and raw.endswith('```'):
        raw = raw[7:-3].strip()
    data = json.loads(raw)
    kind = data['kind']
    if kind not in ('pure_promotion', 'customer_action', 'notice', 'uncertain'):
        raise ValueError('Invalid classification')
    current_body = rows[-1]['body']
    if (kind in ('pure_promotion','uncertain') and _existing_guide(current_body)
            and re.search(r"\b(?:thanks?|thank you) for installing\b",current_body,re.I)
            and not (_BUYER.search(current_body) or _CLEAR_INVITE.search(current_body))):
        return 'notice'
    if _grounded_service_request(data, rows[-1]):
        return 'customer_action'
    if safe and rows[-1].get('_prior_rule') and kind != 'pure_promotion':
        # A model label alone cannot reopen an already verified sales campaign.
        # A concrete, grounded customer service request can override that rule.
        return 'pure_promotion'
    if kind == 'pure_promotion':
        quote = data.get('quote')
        offer = data.get('action_quote')
        if (not safe or data.get('exchange') != 'sender_promotes_to_recipient'
                or data.get('action') != 'optional_offer' or data.get('open_customer_request') is not False
                or data.get('consequence') not in ('none','optional_benefit_only')
                or not _source_excerpt(current_body,quote) or not _source_excerpt(current_body,offer)):
            kind = 'uncertain'
    return kind


def prior_result(source):
    return 'pure_promotion' if source and source[2] and source[1][-1].get('_prior_rule') else 'uncertain'


def preserved(summary, mid):
    return bool(mid and summary.get('priority_message_id') == mid and summary.get('ad_input')
                and summary.get('ad_prior_key') == summary['ad_input'])


def _has_active_danger(summary, mid):
    if not isinstance(summary, dict) or not mid:
        return False
    override = summary.get('priority_override') or {}
    if (override.get('message_id') == mid and override.get('priority') is not None
            and override['priority'] < 5):
        return False
    return ((summary.get('priority_message_id') == mid and summary.get('priority_safety') == 'active')
            or ticket_triage.verified_kind(summary, mid) == 'active_danger')


def effective_result(summary, mid):
    if _has_active_danger(summary, mid):
        return 'uncertain'
    kind=cached(summary,mid) if enabled() else None
    if kind and kind!='uncertain':
        return kind
    return 'pure_promotion' if preserved(summary,mid) else 'uncertain'


def cached(summary, mid):
    entry = summary.get('ad_decision')
    if not isinstance(entry,dict):
        return None
    return (entry.get('kind') if entry.get('status') == 'ready' and entry.get('key')
            and entry.get('key') == summary.get('ad_input') and entry.get('mid') == mid else None)


def _claim(store, tid, mid, key):
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT summary,state FROM mail_threads WHERE mailbox=? AND id=?",
                         (store.mailbox,tid)).fetchone()
        if not row:
            return None, None
        summary = json.loads(row[0])
        if _has_active_danger(summary, mid):
            return None, 'active_danger'
        if row[1] != 'pending':
            return None, None
        if summary.get('latest_customer_message_id') != mid:
            return None, 'stale'
        if summary.get('ad_input') and summary['ad_input'] != key:
            return None, 'stale'
        if not summary.get('ad_input'):
            return None, None
        prior = summary.get('ad_decision')
        if not isinstance(prior,dict):
            prior = {}
        now = time.time()
        if prior.get('key') == key and prior.get('mid') == mid:
            if (prior.get('status') == 'running' and prior.get('attempts',0) >= 3
                    and prior.get('next',0) <= now):
                ended = dict(key=key,mid=mid,attempts=prior['attempts'],status='exhausted',kind='uncertain')
                db.execute("UPDATE mail_threads SET summary=json_set(summary,'$.ad_decision',json(?)) "
                           "WHERE mailbox=? AND id=?", (json.dumps(ended),store.mailbox,tid))
                return None, 'uncertain'
            if cached(summary, mid) or prior.get('next',0)>now or prior.get('attempts',0)>=3:
                return None, cached(summary,mid) or ('in_progress' if prior.get('status') == 'running' else 'uncertain')
        else:
            prior = {}
        mark = dict(mid=mid,key=key,status='running',lease=uuid.uuid4().hex,
                    attempts=prior.get('attempts',0)+1,next=now+60)
        db.execute("UPDATE mail_threads SET summary=json_set(summary,'$.ad_decision',json(?)) WHERE mailbox=? AND id=?",
                   (json.dumps(mark),store.mailbox,tid))
        return mark, None


def _finish(store, tid, mark, kind, model):
    result = {k:mark[k] for k in ('mid','key','attempts')}
    result.update(kind=kind or 'uncertain',model=model,status='ready' if kind else ('exhausted' if mark['attempts']>=3 else 'retry'),
                  next=0 if kind else time.time()+120*mark['attempts'])
    with store.connection() as db:
        # Triage may have verified danger while the provider held the lease.
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT summary FROM mail_threads WHERE mailbox=? AND id=?",
                         (store.mailbox, tid)).fetchone()
        veto = row and _has_active_danger(json.loads(row[0]), mark['mid'])
        if veto:
            result.update(kind='uncertain', status='ready', next=0)
        return bool(db.execute("""UPDATE mail_threads SET summary=json_set(summary,'$.ad_decision',json(?))
            WHERE mailbox=? AND id=? AND state='pending' AND json_extract(summary,'$.latest_customer_message_id')=?
            AND json_extract(summary,'$.ad_input')=? AND json_extract(summary,'$.ad_decision.lease')=?""",
            (json.dumps(result),store.mailbox,tid,mark['mid'],mark['key'],mark['lease'])).rowcount) and not veto


def _offline_result(store, tid, mid, source):
    if not hasattr(store, 'connection'):
        return prior_result(source)
    with store.connection() as db:
        row = db.execute("SELECT summary,state FROM mail_threads WHERE mailbox=? AND id=?",
                         (store.mailbox,tid)).fetchone()
    if row:
        summary = json.loads(row[0])
        if (_has_active_danger(summary, mid) or row[1] != 'pending' or summary.get('latest_customer_message_id') != mid
                or summary.get('ad_input') not in (None, '', source[0])):
            return 'uncertain'
        if summary.get('ad_input') == source[0] and enabled():
            known = cached(summary,mid)
            if known and known != 'uncertain':
                return known
    return prior_result(source)


async def decide(store, tid, mid, source, settings, provider=None, guard=None, *, detached=False):
    if not source:
        return 'uncertain'
    if not enabled() or not settings.llm_api_key:
        return await asyncio.to_thread(_offline_result,store,tid,mid,source)
    if guard:
        await asyncio.to_thread(guard)
    mark, prior = await asyncio.to_thread(_claim,store,tid,mid,source[0])
    if prior == 'in_progress' and detached:
        # The scorer owns this exact request. Await its bounded verdict instead
        # of paying twice or creating a draft during the classification.
        for _ in range(54):
            await asyncio.sleep(.5)
            mark, prior = await asyncio.to_thread(_claim,store,tid,mid,source[0])
            if prior != 'in_progress':
                break
    if prior in ('stale', 'active_danger'):
        return 'uncertain'
    if prior:
        return prior_result(source) if prior in ('uncertain','in_progress') and prior_result(source)=='pure_promotion' else prior
    if not mark and not detached:
        return 'uncertain'
    from app.llm_providers import build_llm_provider
    try:
        kind = await judge(source,provider or build_llm_provider(settings))
    except Exception:
        kind = None
    if guard:
        await asyncio.to_thread(guard)
    if mark and not await asyncio.to_thread(_finish,store,tid,mark,kind,settings.llm_model):
        return 'uncertain'
    return prior_result(source) if kind in (None,'uncertain') else kind


def _quarantine(store, tid, summary_dict, reason='invalid'):
    """Back off this input only. Never displace a newer decision or a live lease."""
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT summary FROM mail_threads
                            WHERE mailbox=? AND id=? AND state='pending' AND recent=1""",
                         (store.mailbox, tid)).fetchone()
        if not row:
            return
        try:
            current = json.loads(row[0])
        except (ValueError, TypeError):
            current = None
        if not isinstance(current, dict):
            # json_set cannot attach a decision to a corrupt or scalar root.
            current = {'ad_input': ''}
        elif not isinstance(summary_dict, dict):
            return  # The mirror repaired this row while we waited for the lock.
        mid = current.get('latest_customer_message_id')
        raw_key = current.get('ad_input')
        if not isinstance(raw_key, str) or not raw_key or not isinstance(mid, str) or not mid:
            current['ad_decision'] = dict(status='exhausted', attempts=3, kind='uncertain',
                                          mid=mid if isinstance(mid, str) else '',
                                          key=raw_key if isinstance(raw_key, str) else '',
                                          next=time.time() + 3600)
            db.execute("UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=?",
                       (json.dumps(current, ensure_ascii=False), store.mailbox, tid))
            return
        if summary_dict.get('latest_customer_message_id') != mid or summary_dict.get('ad_input') != raw_key:
            return
        prior = current.get('ad_decision')
        if not isinstance(prior, dict) or prior.get('mid') != mid or prior.get('key') != raw_key:
            prior = {}
        now = time.time()
        if prior.get('status') in ('ready', 'exhausted') or prior.get('next', 0) > now:
            return
        attempts = prior.get('attempts', 0) + 1
        decision = dict(mid=mid, key=raw_key, attempts=attempts, kind='uncertain', reason=reason,
                        status='exhausted' if attempts >= 3 else 'retry', next=now + 120 * attempts)
        db.execute("UPDATE mail_threads SET summary=json_set(summary,'$.ad_decision',json(?)) "
                   "WHERE mailbox=? AND id=?", (json.dumps(decision), store.mailbox, tid))


async def next_pending(store, settings, guard=None):
    if not enabled() or not settings.llm_api_key:
        return
    from app.mail_ad_backfill import reconcile
    def read():
        with store.connection() as db:
            try:
                reconcile(db,apply=True,mailbox=store.mailbox,limit=4)
            except (sqlite3.OperationalError, AttributeError) as exc:
                # Legacy backfill expects valid JSON objects before candidate filtering.
                if isinstance(exc, sqlite3.OperationalError) and 'malformed JSON' not in str(exc):
                    raise
                broken = db.execute("""SELECT id FROM mail_threads
                    WHERE mailbox=? AND state='pending' AND recent=1
                    AND CASE WHEN json_valid(summary) THEN json_type(summary)!='object' ELSE 1 END
                    LIMIT 1""", (store.mailbox,)).fetchone()
                if broken:
                    return broken[0], None, None
                if isinstance(exc, AttributeError):
                    raise
            candidates = db.execute("""SELECT id,summary,snapshot FROM mail_threads
                WHERE mailbox=? AND state='pending' AND recent=1 AND json_valid(summary)
                AND (length(json_extract(summary,'$.ad_input'))>0 OR json_type(summary,'$.ad_input')='null')
                AND coalesce(json_extract(summary,'$.ad_decision.status'),'') NOT IN ('ready','exhausted')
                AND coalesce(json_extract(summary,'$.ad_decision.next'),0)<=?
                AND (coalesce(json_extract(summary,'$.ad_decision.attempts'),0)<3
                     OR json_extract(summary,'$.ad_decision.status')='running')
                ORDER BY latest_ms DESC,id""", (store.mailbox, time.time()))
            for tid, raw, packed in candidates:
                summary = {}
                try:
                    summary = json.loads(raw)
                    mid = summary.get('latest_customer_message_id')
                    if not isinstance(summary.get('ad_input'), str) or not isinstance(mid, str) or not mid:
                        return tid, summary, None
                    if _has_active_danger(summary, mid):
                        continue
                    view = json.loads(zlib.decompress(packed))
                    ctx = score_context(view, mid, store.mailbox)
                    source = inputs(ctx, store.mailbox) if ctx else None
                    if source and source[0] == summary.get('ad_input'):
                        return tid, summary, source
                except Exception:
                    pass
                return tid, summary, None

    row = await asyncio.to_thread(read)
    if not row:
        return
    tid, summary, source = row
    if not source:
        if guard:
            await asyncio.to_thread(guard)
        await asyncio.to_thread(_quarantine, store, tid, summary)
        return
    await decide(store, tid, summary['latest_customer_message_id'], source, settings, guard=guard)


def already_confirmed(ctx, mailbox, tid):
    from app.mail_sync import store
    turns = [t for t in ctx.get('turns',[]) if not t.get('is_draft') and t.get('role')!='draft']
    if not turns:
        return False
    mid=turns[-1].get('id')
    current=score_context(ctx,mid,mailbox)
    source=inputs(current,mailbox) if current else None
    if not source:
        return False
    archive=store()
    if not hasattr(archive,'connection'):
        return False
    with archive.connection() as db:
        row=db.execute("SELECT summary FROM mail_threads WHERE mailbox=? AND id=? AND state='pending'",
                       (mailbox,tid)).fetchone()
    if not row:
        return False
    summary=json.loads(row[0])
    if summary.get('latest_customer_message_id') != mid or _has_active_danger(summary, mid):
        return False
    if 'ad_input' not in summary and summary.get('priority_message_id') == mid:
        return summary.get('priority_code') == 'promotion' and prior_result(source) == 'pure_promotion'
    return summary.get('ad_input')==source[0] and effective_result(summary,mid)=='pure_promotion'


async def before_draft(ctx,settings,provider):
    from app import mail_sync, mailboxes
    if not ctx.get('thread_id'):
        return 'uncertain'
    source=inputs(ctx,settings.support_email)
    if not source or not source[2]:
        return 'uncertain'
    archive=await asyncio.to_thread(mail_sync.store)
    if getattr(archive, 'mailbox', '') != settings.support_email.lower():
        return 'uncertain'
    mid = next(t['id'] for t in reversed(ctx['turns']) if not t.get('is_draft') and t.get('role') != 'draft')
    return await decide(archive,ctx['thread_id'],mid,source,settings,provider,guard=mailboxes.recheck,detached=True)
