"""Read Messenger display names in the configured Page's scoped identity space."""
from collections import defaultdict
import hmac
import logging
import os
import re
import time
import unicodedata
from urllib.parse import quote

from app.instagram_connection import graph
from app.meta_messaging import secret

log = logging.getLogger(__name__)
FIELDS = 'participants{id,name},messages.limit(3){from{id,name},to{id,name}}'


def valid_name(value, brand_names=()):
    if not isinstance(value, str) or not value.strip() or len(value)>256:
        return None
    name = value.strip()
    if (not any(c.isalpha() for c in name) or any(unicodedata.category(c)=='Cc' for c in name)
            or name.casefold() in {'ikarao','facebook user','facebook 用户','facebook用户',
                                   *(n.casefold() for n in brand_names if isinstance(n,str))}):
        return None
    return name


def conversation_names(page, conversations, wanted, *, observed, historical):
    def record(pair, dest):
        if not isinstance(pair,list) or not all(isinstance(p,dict) for p in pair):
            return
        brand = [p for p in pair if p.get('id')==page]
        if not brand:
            return
        for p in pair:
            peer = p.get('id')
            if peer!=page and peer in wanted:
                dest[peer].add(valid_name(p.get('name'), [b.get('name') for b in brand]))
    for conv in conversations:
        record((conv.get('participants') or {}).get('data'),observed)
        for msg in (conv.get('messages') or {}).get('data',[]):
            to = (msg.get('to') or {}).get('data',[])
            if len(to)==1:
                record([msg.get('from'),to[0]],historical)


def connection(page):
    version = os.getenv('META_GRAPH_VERSION','')
    if page!=os.getenv('META_PAGE_ID') or not re.fullmatch('[0-9]{1,32}',page) or not re.fullmatch(r'v\d+\.\d+',version):
        raise ValueError('invalid_page_binding')
    token = secret('META_PAGE_TOKEN_FILE').decode('ascii')
    proof = hmac.digest(secret('META_APP_SECRET_FILE'),token.encode(),'sha256').hex()
    return version,token,proof


def message_name(page, peer, mid):
    if not mid or len(mid)>512 or peer==page:
        return None
    version,token,proof = connection(page)
    msg = graph(version,'GET',quote(mid,safe=''),{'fields':'id,from{id,name},to{id,name}',
                                                  'appsecret_proof':proof},token)
    if msg.get('id')!=mid:
        return None
    names = defaultdict(set)
    conversation_names(page,[{'messages':{'data':[msg]}}],{peer},observed={},historical=names)
    values = names.get(peer)
    if values and None not in values and len(values)==1:
        return next(iter(values))


def lookup(page, peers, *, targeted=False):
    peers = {p for p in peers if isinstance(p,str) and re.fullmatch('[0-9]{1,32}',p) and p!=page}
    if not peers:
        return {},{}
    version,token,proof = connection(page)
    params = dict(platform='messenger',fields=FIELDS,limit=25,appsecret_proof=proof)
    if targeted:
        if len(peers)!=1:
            raise ValueError('expected_one_peer')
        params['user_id'] = next(iter(peers))
    observed, historical = defaultdict(set), defaultdict(set)
    cursors = set()
    while True:
        data = graph(version,'GET',page+'/conversations',params,token)
        if not isinstance(data.get('data'),list):
            raise ValueError('invalid_page')
        conversation_names(page,data['data'],peers,observed=observed,historical=historical)
        paging = data.get('paging') or {}
        if not paging.get('next'):
            break
        after = (paging.get('cursors') or {}).get('after')
        if not after or after in cursors or len(cursors)>=(5 if targeted else 200):
            raise ValueError('incomplete_paging')
        cursors.add(after)
        params['after'] = after
    result, unresolved = {}, {}
    for peer in peers:
        # A redacted or ambiguous current participant must not be resurrected from history.
        source = 'participants' if peer in observed else 'message_participant'
        names = observed.get(peer) if peer in observed else historical.get(peer)
        if names and None not in names and len(names)==1:
            result[peer] = (next(iter(names)),source)
        else:
            unresolved[peer] = ('no_exact_peer' if not names else
                                'name_unavailable' if names=={None} else 'conflicting_names')
    return result, unresolved


def belongs(row,page,peer):
    return bool(row and row.get('kind')=='social-thread:facebook:'+page and row.get('asset_id')==page
                and row.get('channel')=='facebook' and row.get('peer_id')==peer and page!=peer)


def save_name(store,page,peer,name,source,checked):
    from app.social_inbox import digest
    if not valid_name(name) or source not in ('participants','message_participant','bound_message'):
        return False
    def merge(old):
        if not belongs(old,page,peer) or old.get('peer_name_checked_at',0)>checked:
            return None,False
        return {**old,'peer_name':name,'peer_name_verified':True,
                'peer_name_source':source,'peer_name_checked_at':checked},True
    return store._atomic('social-thread:'+digest('facebook',page,peer),merge)


def refresh_contacts(page,peers):
    from app.social_inbox import db, digest
    if page!=os.getenv('META_PAGE_ID') or not re.fullmatch('[0-9]{1,32}',page):
        return
    try:
        store = db()
        for peer in peers:
            if peer==page or not re.fullmatch('[0-9]{1,32}',peer):
                continue
            now = int(time.time())
            def claim(old):
                if (not belongs(old,page,peer) or old.get('peer_name_retry_at',0)>now
                        or (old.get('peer_name_verified') is True and old.get('peer_name_checked_at',0)>now-86400)):
                    return None,False
                return {**old,'peer_name_retry_at':now+900},(old.get('last_mid'),)
            claimed = store._atomic('social-thread:'+digest('facebook',page,peer),claim)
            if not claimed:
                continue
            try:
                found,missing = lookup(page,{peer},targeted=True)
                if peer in found:
                    save_name(store,page,peer,*found[peer],now)
                elif missing.get(peer)=='no_exact_peer':
                    name = message_name(page,peer,claimed[0])
                    if name:
                        save_name(store,page,peer,name,'bound_message',now)
            except Exception:
                log.warning('Facebook contact lookup deferred')
                break
    except Exception:
        log.warning('Facebook contact enrichment incomplete')
