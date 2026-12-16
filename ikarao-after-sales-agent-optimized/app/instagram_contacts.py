"""Resolve display metadata without changing conversation or recipient identifiers."""
import logging
import re
import time

from fastapi import HTTPException


log = logging.getLogger(__name__)

def valid_username(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._]{1,30}', value):
        return None
    return value


def save_profile(store, asset, peer, profile, *, checked_at=0):
    from app.social_inbox import digest, thread_kind
    if not isinstance(profile, dict) or asset == peer or profile.get('id') != peer:
        return False
    username = valid_username(profile.get('username'))
    if not username:
        return False

    def merge(old):
        if (not old or old.get('kind') != thread_kind('instagram', asset)
                or old.get('peer_id') != peer or old.get('asset_id') != asset):
            return None, False
        if checked_at and old.get('peer_profile_checked_at', 0) > checked_at:
            return None, False
        updates = {'peer_username': username, 'peer_username_verified': True}
        if checked_at:
            updates['peer_profile_checked_at'] = checked_at
        if all(old.get(k) == v for k, v in updates.items()):
            return None, False
        return {**old, **updates}, True

    return store._atomic('social-thread:' + digest('instagram', asset, peer), merge)


def refresh_contacts(asset, peers):
    from app import instagram_connection as ig
    from app.social_inbox import db, digest
    try:
        app, _, brand, version, _ = ig.configuration()
        grant = ig.active_grant()
        if not grant or asset != brand or grant.get('asset') != brand or grant.get('app') != app:
            return
        token = ig.token_for(grant)
        store = db()
        for peer in peers:
            if peer == asset or not re.fullmatch(r'[0-9]{1,32}', peer):
                continue
            thread = store.get('social-thread:' + digest('instagram', asset, peer))
            now = int(time.time())
            if not thread or (thread.get('peer_username_verified') is True
                              and thread.get('peer_profile_checked_at', 0) > now - 86400):
                continue
            try:
                profile = ig.graph(version, 'GET', peer, {'fields': 'id,username'}, token)
                save_profile(store, asset, peer, profile, checked_at=now)
            except HTTPException:
                log.info('Instagram contact profile unavailable')
    except Exception:
        # A lookup failure must never prevent, retry or duplicate message delivery.
        log.warning('Instagram contact enrichment incomplete')
