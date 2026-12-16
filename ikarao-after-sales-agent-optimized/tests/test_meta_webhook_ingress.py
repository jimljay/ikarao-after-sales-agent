import hashlib
import hmac
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import meta_messaging as hook
from app import meta_webhook_diagnostics as diag
from app import social_inbox
import test_meta_messaging as fixtures


class WebhookIngress(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.MetaConnection()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def event(self, mid, **extras):
        event = dict(sender={'id':'peer-fixture'},recipient={'id':'ig1'},timestamp=123,
                     message={'mid':mid,'text':'synthetic-sensitive-text'})
        event.update(extras)
        return event

    def envelope(self, **fields):
        return dict(object='instagram',entry=[dict(id='ig1',**fields)])

    def post(self, payload, path=hook.ALIAS, *, sign=None):
        b = json.dumps(payload,indent=2,ensure_ascii=False).encode()
        sig = hmac.digest(self.fx.key,b if sign is None else sign,'sha256').hex()
        return self.fx.client.post(path,content=b,headers={'x-hub-signature-256':'sha256='+sig})

    def test_alias_and_original_check_exact_bytes_before_any_persistence(self):
        data = self.envelope(messaging=[self.event('one')])
        for path in [hook.ALIAS,hook.ENDPOINT]:
            res = self.fx.client.get(path,params={'hub.mode':'subscribe','hub.challenge':'ok','hub.verify_token':'fixture-verify'})
            self.assertEqual((res.status_code,res.text),(200,'ok'))
            with patch.object(hook,'persist') as save:
                self.assertEqual(self.post(data,path,sign=json.dumps(data).encode()).status_code,403)
                save.assert_not_called()
        self.assertEqual(self.fx.records(),[])

    def test_postback_and_mixed_changes_do_not_create_fake_customer_prose(self):
        event = self.event('a')
        button = {k:v for k,v in event.items() if k!='message'}
        button['postback'] = {'title':'Confirm','payload':'opaque-button-fixture'}
        msg = self.envelope(messaging=[event,button],standby=[event],changes=[
            {'field':'messages','value':self.event('b')},{'field':'messaging_postbacks','value':button}])
        for path in [hook.ENDPOINT,hook.ALIAS]:
            self.assertEqual(self.post(msg,path).status_code,200)
        records = self.fx.records()
        self.assertEqual(len([r for r in records if r['kind']=='meta_postback']),1)
        self.assertEqual(sum(r['kind'].startswith('social-messages:') for r in records),2)
        self.assertEqual([r['payload'] for r in records if r['kind']=='meta_postback'],['opaque-button-fixture'])
        self.assertNotIn('opaque-button-fixture',str([r for r in records if r['kind']!='meta_postback']))
        self.assertFalse(any(r.get('standby_only') for r in records))
        self.assertEqual(self.fx.db._conn.execute("SELECT count(*) FROM operations WHERE key LIKE 'social-thread:%'").fetchone()[0],1)

    def test_storage_error_returns_retryable_response_and_retry_completes_batch(self):
        raw = self.envelope(messaging=[self.event('one'),self.event('two')])
        real = social_inbox.save_message
        def persist(store, rec):
            if rec['message_id']=='two':
                raise OSError()
            real(store,rec)
        with patch.object(social_inbox,'save_message',side_effect=persist):
            self.assertEqual(self.post(raw).status_code,503)
        self.assertEqual(self.post(raw).status_code,200)
        self.assertEqual(sum(r['kind'].startswith('social-messages:') for r in self.fx.records()),2)

    def test_verified_diagnostics_and_expiry(self):
        raw = self.envelope(messaging=[self.event('one')])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, META_WEBHOOK_DIAGNOSTIC_DIR=directory,
                META_WEBHOOK_DIAGNOSTIC_UNTIL=str(int(time.time())+600)):
            self.assertEqual(self.post(raw, sign=b'wrong').status_code,403)
            self.assertFalse(list(Path(directory).iterdir()))
            foreign = self.envelope(messaging=[self.event('one'), self.event('bad',recipient={'id':'other'})])
            self.assertEqual(self.post(foreign).status_code,200)
            self.assertFalse(list(Path(directory).iterdir()))
            with self.assertLogs(diag.log,level='INFO') as logs:
                self.assertEqual(self.post(raw).status_code,200)
            self.assertNotIn('synthetic-sensitive-text',str(logs.output))
            self.assertNotIn('peer-fixture',str(logs.output))
            file, = Path(directory).iterdir()
            expected = json.dumps(raw,indent=2,ensure_ascii=False).encode()
            self.assertEqual(file.read_bytes(),expected)
            self.assertIn(hashlib.sha256(expected).hexdigest(),str(logs.output))
            self.assertEqual(stat.S_IMODE(file.stat().st_mode),0o600)
            diag.maintain(now=time.time()+diag.TTL+1)
            self.assertFalse(list(Path(directory).iterdir()))

    def test_wrong_asset_and_unrelated_graph_updates_have_no_side_effects(self):
        foreign = self.event('one',recipient={'id':'another-account'})
        self.assertEqual(self.post(self.envelope(changes=[
            {'field':'messages','value':foreign},{'field':'comments','value':self.event('ignored')}])).status_code,200)
        self.assertEqual(self.fx.records(),[])
