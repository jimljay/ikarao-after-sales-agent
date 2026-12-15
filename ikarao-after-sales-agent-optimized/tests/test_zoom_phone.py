import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import main
from app.operations import OperationsStore


class ZoomPhoneEvents(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        secret = Path(directory.name, 'token')
        self.key = b'fixture-key'
        secret.write_bytes(self.key + b'\n')
        environment = patch.dict(os.environ, {
            'ZOOM_PHONE_WEBHOOK_SECRET_FILE': str(secret), 'ZOOM_PHONE_ACCOUNT_ID': 'account',
            'ZOOM_PHONE_OWNER_TYPE': 'user', 'ZOOM_PHONE_OWNER_ID': 'target',
            'ZOOM_PHONE_EXTENSION':'802','ZOOM_PHONE_START_AT':'2026-12-15T00:00:00Z',
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.store = OperationsStore('sqlite', str(Path(directory.name, 'operations.db')))
        self.addCleanup(self.store.close)
        mock_store = patch.object(main, 'base_operations', return_value=self.store)
        mock_store.start()
        self.addCleanup(mock_store.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def post(self, event, payload, timestamp=None, key=None):
        raw = json.dumps({'event': event, 'payload': payload}).encode()
        stamp = str(timestamp or int(time.time()))
        sig = hmac.digest(key or self.key, b'v0:' + stamp.encode() + b':' + raw, 'sha256').hex()
        return self.client.post('/webhooks/zoom-phone', content=raw, headers={
            'x-zm-request-timestamp': stamp, 'x-zm-signature': 'v0=' + sig,
        })

    def notification(self, event='phone.recording_completed', account='account', **overrides):
        item = dict(date_time='2026-12-15T01:00:00Z',id='recording', call_id='call', direction='inbound', owner={'type':'user','id':'target'},
                    download_url='private fixture', caller_number='private fixture')
        return self.post(event, {'account_id':account, 'object':{'recordings':[dict(item, **overrides)]}})

    def rows(self):
        return [json.loads(r[0]) for r in self.store._conn.execute('SELECT data FROM operations')]

    def test_challenge_and_signature(self):
        event = 'endpoint.url_validation'
        payload = {'plainToken':'fixture'}
        response = self.post(event, payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'plainToken':'fixture', 'encryptedToken':hmac.new(self.key,b'fixture',hashlib.sha256).hexdigest()})
        self.assertEqual(self.post(event, payload, key=b'other-fixture').status_code, 401)
        self.assertEqual(self.post(event, payload, timestamp=int(time.time())-400).status_code, 401)
        with patch.dict(os.environ, ZOOM_PHONE_WEBHOOK_SECRET_FILE=''):
            self.assertEqual(self.post(event, payload).status_code, 503)
        self.assertEqual(self.rows(), [])

    def test_target_scope(self):
        self.assertEqual(self.notification(account='other').status_code, 403)
        for change in ({'date_time':'2020-01-01T00:00:00Z'},{'direction':'outbound'}, {'owner':None}, {'owner':{'id':'other','type':'user'}},
                       {'owner':{'id':'target','type':'callQueue'}}):
            self.assertEqual(self.notification(**change).status_code, 204)
        with patch.dict(os.environ, ZOOM_PHONE_OWNER_ID=''):
            self.assertEqual(self.notification().status_code, 503)
        self.assertEqual(self.rows(), [])

    def test_merge_and_minimum_fields(self):
        for event in ('phone.recording_transcript_completed','phone.recording_completed','phone.recording_completed'):
            self.assertEqual(self.notification(event).status_code, 204)
        self.assertEqual(self.notification(call_id='other').status_code, 409)
        record,=self.rows()
        self.assertTrue(record.pop('key').startswith('zoom_recording_'))
        self.assertEqual(record,dict(kind='zoom_recording',account_id='account',owner_type='user',caller_number='private fixture',date_time='2026-12-15T01:00:00Z',
                         owner_id='target',recording_id='recording',followup_group=['call','call'],call_id='call',audio_ready=True,transcript_ready=True))

    def test_record_target_and_reviewer_permissions(self):
        from app.zoom_phone import channel_status, authorized_record
        from fastapi import HTTPException
        actor={'id':'reviewer','role':'staff'}
        values={'ZOOM_PHONE_REVIEWER_IDS':'reviewer','ZOOM_PHONE_EXTENSION':'802'}
        with patch.dict(os.environ,values):
            self.notification(owner={'type':'user','id':'target','extension_number':800})
            self.assertEqual(channel_status(actor)['records'],[])
            self.notification(owner={'type':'user','id':'target','extension_number':802},
                              download_url='https://zoom.us/v2/phone/recording/download/audio-id')
            item,=channel_status(actor)['records']
            self.assertNotIn('audio_file',item)
            self.assertEqual(authorized_record(item['key'],actor)['audio_file'],'audio-id')
            for who in ({'id':'other','role':'staff'},{'id':'operator','role':'admin'}):
                with self.assertRaises(HTTPException): authorized_record(item['key'],who)
            self.notification(owner={'type':'user','id':'target','has_access_permission':False})
            self.assertFalse(channel_status(actor)['records'])
            with self.assertRaises(HTTPException): authorized_record(item['key'],actor)

    def test_media_uses_fresh_target_and_zoom_only(self):
        import httpx
        from app import zoom_phone_media as media
        from fastapi import HTTPException
        calls=[]
        def transport(request):
            calls.append((request.url.host,request.url.path,'authorization' in request.headers))
            if request.url.host=='zoom.us':
                return httpx.Response(200,json={'access_token':'synthetic','scope':' '.join(media.SCOPE),'expires_in':3600})
            if request.url.host=='api.zoom.us':
                return httpx.Response(302,headers={'location':'https://example.zoom.us/transcript/content'})
            return httpx.Response(200,json={'segments':[{'text':'Synthetic transcript.'}]})
        with patch.dict(os.environ,ZOOM_PHONE_CLIENT_ID='synthetic',ZOOM_PHONE_CLIENT_SECRET_FILE=os.environ['ZOOM_PHONE_WEBHOOK_SECRET_FILE']),              patch.object(media,'_cached',None),patch.object(httpx,'HTTPTransport',side_effect=lambda **kw:httpx.MockTransport(transport)):
            for _ in range(2):
                result=media.get_media({'transcript_file':'example-id'},'transcript')
                self.assertEqual(result['text'],'Synthetic transcript.')
        self.assertEqual(calls.count(('zoom.us','/oauth/token',True)),1)
        self.assertEqual(calls.count(('example.zoom.us','/transcript/content',False)),2)
        self.assertIsNone(media.media_id('https://example.org/recording/download/audio','audio'))
