import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from app import main
from app.operations import OperationsStore
from app.zoom_phone import authorized_record, channel_status, store_events, timestamp
from scripts import sync_zoom_recordings as zoom
from fastapi import HTTPException


class ZoomFetchDeadline(unittest.TestCase):
    def test_request_and_body_share_one_deadline(self):
        with patch.object(zoom.time, 'monotonic', return_value=100.0) as clock, \
                patch.object(zoom, 'request', wraps=zoom.request) as request:
            def slow_page():
                yield b'{"recordings":'
                clock.return_value = 131.0
                yield b'[]}'

            response = httpx.Response(200, content=slow_page())

            def handle(req):
                clock.return_value = 110.0
                return response

            with httpx.MockTransport(handle) as transport, self.assertRaises(HTTPException) as error:
                zoom.fetch_json(transport, {}, 'recordings')
            request.assert_called_once_with(transport, 'GET', zoom.ROOT + 'recordings', {}, deadline=130.0)
            self.assertEqual(error.exception.status_code, 504)
            self.assertTrue(response.is_closed)


class ZoomCatchup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        secret = Path(tmp.name, 'secret')
        secret.write_text('fixture')
        self.target = ('account', 'user', 'owner')
        self.begin = timestamp('2026-12-15T00:00:00Z')
        self.now = self.begin + 3600
        self.agent = {'id': 'authorized', 'role': 'staff'}
        env = dict(ZOOM_PHONE_EXTENSION='802', ZOOM_PHONE_ACCOUNT_ID='account', ZOOM_PHONE_OWNER_TYPE='user',
                   ZOOM_PHONE_OWNER_ID='owner', ZOOM_PHONE_REVIEWER_IDS='authorized',
                   ZOOM_PHONE_START_AT='2026-12-15T00:00:00Z', ZOOM_PHONE_WEBHOOK_SECRET_FILE=str(secret))
        self.enterContext(patch.dict(os.environ, env))
        self.store = OperationsStore('sqlite', str(Path(tmp.name, 'operations.db')))
        self.addCleanup(self.store.close)
        self.enterContext(patch.object(main, 'base_operations', return_value=self.store))
        self.owner = {'id': 'owner', 'type': 'user', 'extension_number': 802}
        self.row = dict(owner={**self.owner,'has_access_permission':True}, recording_type='Automatic',
                        id='r1', call_id='c1', call_element_id='e1', direction='inbound', date_time=zoom.iso(self.now))
        self.detail = None
        self.rows = [self.row]

    def get(self, path):
        if path.startswith('call_element/'):
            return self.row if self.detail is None else self.detail
        from urllib.parse import parse_qs, urlsplit
        query = parse_qs(urlsplit(path).query)
        self.assertRegex(query['from'][0], r'Z$')
        self.assertRegex(query['to'][0], r'Z$')
        return {'recordings':self.rows}

    def run_scan(self, now=None):
        return zoom.sync(self.get,self.store,self.target,self.begin,now or self.now)

    def visible(self):
        return channel_status(self.agent)['records']

    def test_missed_callback_then_delayed_media_and_duplicate_signed_notifications(self):
        self.run_scan()
        row, = self.visible()
        key = row['key']
        self.assertFalse(row.get('audio_ready'))
        self.assertFalse(row.get('transcript_ready'))
        self.row['download_url'] = 'https://zoom.us/phone/recording/download/audio'
        self.run_scan()
        self.assertTrue(authorized_record(key,self.agent)['audio_ready'])
        self.row['transcript_download_url'] = 'https://zoom.us/phone/recording_transcript/download/transcript'
        store_events(*self.target, 'audio_ready', [self.row], self.begin)
        self.run_scan()
        store_events(*self.target, 'transcript_ready', [self.row], self.begin)
        saved = authorized_record(key,self.agent)
        self.assertEqual((saved['audio_file'],saved['transcript_file']),('audio','transcript'))
        self.assertEqual([r['key'] for r in self.visible()],[key])
        self.assertEqual(self.run_scan()['recent']['matched'],1)

    def test_missing_permission_and_wrong_owner_never_grant_and_real_denial_sticks(self):
        self.row['owner'] = self.owner
        self.row['download_url'] = 'https://zoom.us/phone/recording/download/a'
        self.detail = dict(self.row,owner=dict(self.owner,id='different',has_access_permission=True))
        self.run_scan()
        self.assertEqual(self.visible(),[])
        key, = [r[0] for r in self.store._conn.execute("SELECT key FROM operations WHERE kind='zoom_access_pending'")]
        with self.assertRaises(HTTPException):
            authorized_record(key,self.agent)
        self.detail = dict(self.row,owner=dict(self.owner,has_access_permission=True))
        self.run_scan(self.now + 901)
        self.assertEqual([r['key'] for r in self.visible()],[key])
        self.row['owner'] = dict(self.owner,has_access_permission=False)
        self.run_scan(self.now + 1802)
        self.assertEqual(self.visible(),[])
        with self.assertRaises(HTTPException):
            channel_status(dict(self.agent,id='other'))

    def test_poll_with_unknown_permission_followed_by_a_signed_event(self):
        self.row['owner'] = self.owner
        self.run_scan()
        self.assertEqual(self.visible(),[])
        self.row['owner'] = dict(self.owner,has_access_permission=True)
        store_events(*self.target,'audio_ready',[self.row],self.begin)
        self.assertEqual(len(self.visible()),1)
        self.assertFalse(self.visible()[0]['audio_ready'])

    def test_list_alone_cannot_authorize_an_audio_file(self):
        self.row['download_url']='https://zoom.us/recording/download/file'
        for detail in (dict(self.row,owner=self.owner),dict(self.row,call_element_id='different')):
            self.detail=detail
            self.run_scan()
            self.assertEqual(self.visible(),[])
        self.detail=dict(self.row)
        self.run_scan(self.now+901)
        self.assertTrue(self.visible()[0]['audio_ready'])
        self.detail=dict(self.row,owner=self.owner)
        self.run_scan(self.now+1802)
        self.assertFalse(self.visible()[0]['audio_ready'])

    def test_existing_explicit_denial_can_only_change_on_matching_permission(self):
        self.row['owner'] = dict(self.owner,has_access_permission=False)
        store_events(*self.target,'audio_ready',[self.row],self.begin)
        self.row['owner'] = self.owner
        self.run_scan()
        self.assertEqual(self.visible(),[])
        self.detail = dict(self.row,owner=dict(self.owner,has_access_permission=True))
        self.run_scan(self.now+901)
        self.assertEqual(len(self.visible()),1)

    def test_repeated_revocation_during_detail_poll_blocks_stale_grant(self):
        self.row['download_url'] = 'https://zoom.us/phone/recording/download/a'
        revoked_row = dict(self.row, owner=dict(self.owner, has_access_permission=False))
        store_events(*self.target, 'audio_ready', [revoked_row], self.begin, allow_create_restricted=True)
        original, = self.store.zoom_recordings(*self.target)
        self.assertTrue(original['restricted'])
        self.assertTrue(original['audio_ready'])
        self.assertFalse(original.get('transcript_ready'))

        def get(path):
            if path.startswith('call_element/'):
                store_events(*self.target, 'transcript_ready', [revoked_row], self.begin)
                return self.row
            return self.get(path)

        zoom.reconcile(get, self.store, self.target, self.begin, self.now,
                       check_details=True, new_from=self.begin)
        self.assertEqual(self.visible(), [])
        with self.assertRaises(HTTPException) as error:
            authorized_record(original['key'], self.agent)
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.store.get(original['key'])['revocation_seq'], original['revocation_seq']+1)

    def test_recheck_revokes_previous_access_when_only_details_deny(self):
        self.run_scan()
        key = self.visible()[0]['key']
        self.row['owner'] = self.owner
        self.detail = dict(self.row,owner=dict(self.owner,has_access_permission=False))
        self.run_scan(self.now + 901)
        self.assertEqual(self.visible(), [])
        with self.assertRaises(HTTPException):
            authorized_record(key,self.agent)

    def test_deleted_record_is_hidden_and_no_deleted_row_is_created(self):
        self.run_scan()
        self.detail = dict(self.row,soft_deleted=True)
        self.run_scan(self.now + 901)
        self.assertEqual(self.visible(), [])
        self.rows = [dict(self.row,soft_deleted=True),dict(self.row,id='never-seen',soft_deleted=True)]
        self.run_scan(self.now + 1802)
        self.assertEqual(len(self.store.zoom_recordings(*self.target)),1)
        self.assertEqual(self.visible(), [])

    def test_detail_soft_deletion_only_restricts_existing_record(self):
        self.row['soft_deleted'] = False
        self.detail = dict(self.row, soft_deleted=True)
        counts = self.run_scan()
        self.assertEqual(self.store.zoom_recordings(*self.target), [])
        self.assertEqual(counts['recent'], {'eligible': 1, 'deleted': 1})

        store_events(*self.target, 'audio_ready', [self.row], self.begin)
        original, = self.store.zoom_recordings(*self.target)
        self.assertFalse(original.get('restricted'))
        counts = zoom.reconcile(self.get, self.store, self.target, self.begin, self.now,
                                check_details=True, new_from=self.begin)
        self.assertEqual(counts, {'eligible': 1, 'deleted': 1})
        self.assertEqual(self.store.zoom_recordings(*self.target),
                         [{**original, 'restricted': True, 'owner_denied': True, 'revocation_seq': 1}])
        self.assertEqual(self.visible(), [])

    def test_matches_requires_explicit_automatic_type_and_owner_extension(self):
        no_type = self.row.copy()
        del no_type['recording_type']
        no_extension = self.owner.copy()
        del no_extension['extension_number']
        for row in (None, no_type, dict(self.row, recording_type=None), dict(self.row, recording_type='OnDemand'),
                    dict(self.row, owner=no_extension), dict(self.row, owner=dict(self.owner, extension_number=None)),
                    dict(self.row, accepted_by={'extension_number': None}),
                    dict(self.row, accepted_by={'extension_number': 803}), dict(self.row, accepted_by=[]),
                    dict(self.row, accepted_by='802'), dict(self.row, id=''), dict(self.row, id=1),
                    dict(self.row, date_time=zoom.iso(self.now + 1))):
            with self.subTest(row=row):
                self.assertFalse(zoom.matches(row, self.target, self.begin, self.now))
        for accepted in (None, {}, {'extension_number': '802'}):
            with self.subTest(accepted=accepted):
                row = dict(self.row, accepted_by=accepted)
                self.assertTrue(zoom.matches(row, self.target, self.begin, self.now))

    def test_matches_uses_configured_extension_or_802(self):
        with patch.dict(os.environ, ZOOM_PHONE_EXTENSION='803'):
            self.assertFalse(zoom.matches(self.row, self.target, self.begin, self.now))
            row = dict(self.row, owner=dict(self.owner, extension_number=803), accepted_by={'extension_number': 803})
            self.assertTrue(zoom.matches(row, self.target, self.begin, self.now))
        with patch.dict(os.environ, ZOOM_PHONE_EXTENSION=''):
            self.assertTrue(zoom.matches(self.row, self.target, self.begin, self.now))

    def test_only_exact_automatic_802_inbound_is_accepted(self):
        self.rows = [dict(self.row,id='a',direction='outbound'),
                     dict(self.row,id='b',owner=dict(self.owner,extension_number=801)),
                     dict(self.row,id='c',owner=dict(self.owner,id='other')),
                     dict(self.row,id='d',accepted_by={'extension_number':803}),
                     dict(self.row,id='e',recording_type='OnDemand'),
                     dict(self.row,id='f',date_time=zoom.iso(self.begin-50)), self.row]
        self.run_scan()
        self.assertEqual(len(self.visible()),1)

    def test_previous_import_is_rechecked_without_importing_other_older_calls(self):
        self.row['date_time'] = zoom.iso(self.begin - zoom.DAY)
        old = dict(self.row, id='not_imported')
        store_events(*self.target,'audio_ready',[self.row],self.begin - 2*zoom.DAY)
        self.row['owner'] = dict(self.owner,has_access_permission=False)
        self.rows.append(old)
        self.run_scan()
        self.assertEqual(self.visible(),[])
        all_saved = self.store.zoom_recordings(*self.target)
        self.assertEqual([r['recording_id'] for r in all_saved],['r1'])

    def test_page_failure_retry_restart_and_late_old_transcript(self):
        responses = [{'recordings':[self.row], 'next_page_token':'another'}, zoom.ListError(429,300)]
        def get(path):
            if path.startswith('call_element/'):
                return self.row if self.detail is None else self.detail
            item = responses.pop(0)
            if isinstance(item,Exception):
                raise item
            return item
        with self.assertRaises(zoom.ListError):
            zoom.sync(get,self.store,self.target,self.begin,self.now)
        self.assertEqual(self.run_scan(self.now+120),{'backoff':True})
        self.assertEqual(len(self.visible()),1)
        self.run_scan(self.now+301)
        self.row['transcript_download_url'] = 'https://zoom.us/phone/recording_transcript/download/late'
        self.run_scan(self.now+zoom.DAY*3)
        self.assertFalse(self.visible()[0]['transcript_ready'])
        self.assertEqual(self.store.zoom_recordings(*self.target)[0]['transcript_file'], 'late')
