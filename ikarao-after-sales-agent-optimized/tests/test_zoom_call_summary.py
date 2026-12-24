"""Isolated summary regressions using the real store and 802 authorization checks."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app import zoom_call_summary as summary
from app import zoom_personal_media as personal
from app import llm_providers, zoom_phone_media, zoom_summary_repair, zoom_user_history
from app.operations import OperationsStore

TRANSCRIPT = [
    "My Shell S2 charges but the battery indicator never goes up.",
    "I tried a second cable and wall charger. The battery still shows 12 percent.",
    "You can call me back at +1 202-555-0146. The name sounds like Erin, but the last name isn't clear.",
    "My email is er… at example dot net. I'm not sure you heard that right.",
    "I'll check the charging issue and call you Friday at 2 p.m. Eastern time.",
    "My device says SN S2-EXAMPLE-09 and my order is TEST-402."
]
SECTIONS = {
    'requests': [{'text': '希望解决 Shell S2 电量不增长的问题。', 'line': 1, 'quote': TRANSCRIPT[0]}],
    'checks': [{'text': '已换线和充电器。', 'line': 2, 'quote': 'I tried a second cable and wall charger.'}],
    'results': [{'text': '电量仍为 12%。', 'line': 2, 'quote': 'The battery still shows 12 percent.'}],
    'commitments': [{'text': '核查充电问题后按约回拨。', 'owner': 'support', 'line': 5, 'quote': TRANSCRIPT[4],
                     'timing': 'Friday at 2 p.m.', 'timezone': 'Eastern time'}],
    'next_steps': [{'text': '核查充电问题，并在周五下午 2 点（美东时间）回拨。', 'owner': 'support',
                    'line': 5, 'quote': TRANSCRIPT[4], 'timing': 'Friday at 2 p.m.', 'timezone': 'Eastern time'}],
    'contacts': [
        {'type': 'name', 'value': 'Erin', 'uncertain': True, 'line': 3, 'quote': TRANSCRIPT[2]},
        {'type': 'email', 'value': '', 'uncertain': True, 'line': 4, 'quote': TRANSCRIPT[3]},
        {'type': 'callback_number', 'value': '+1 202-555-0146', 'uncertain': False,
         'line': 3, 'quote': 'You can call me back at +1 202-555-0146.'},
        {'type': 'model', 'value': 'Shell S2', 'uncertain': False, 'line': 1, 'quote': TRANSCRIPT[0]},
        {'type': 'serial_number', 'value': 'S2-EXAMPLE-09', 'uncertain': False, 'line': 6, 'quote': TRANSCRIPT[5]},
        {'type': 'order_number', 'value': 'TEST-402', 'uncertain': False, 'line': 6, 'quote': TRANSCRIPT[5]}
    ],
}


class FixtureModel:
    def __init__(self):
        self.calls = 0

    async def generate_with_tools(self, **request):
        self.calls += 1
        if request['tools'] or request['attachments']:
            raise AssertionError('summaries do not use tools or attachments')
        assert json.loads(request['user_prompt'])[0]['source'] == TRANSCRIPT[0]
        return SimpleNamespace(raw_text=json.dumps(SECTIONS, ensure_ascii=False))


class ZoomCallSummary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name)/'operations.db')
        self.store = OperationsStore('sqlite', self.path)
        self.addCleanup(self.store.close)
        self.target = ('summary-account','user','member-802')
        self.now = time.time()
        self.row = dict(key='zoom_history_summary', call_id='call', call_element_id='element',
                        recording_id='recording', caller_number='+1 202-555-0111',
                        date_time='2026-12-18T00:48:33Z', member_automatic=True, result='已接')
        self.save_history()
        self.data = dict(text='\n'.join(TRANSCRIPT), cues={'1': 1.5, '5': 16})
        self.model = FixtureModel()
        self.grant = Path(temp.name)/'member-grant'
        self.scopes(personal.TEXT)
        for context in (patch.dict(os.environ, ZOOM_PHONE_EXTENSION='802', ZOOM_CALL_SUMMARY_ENABLED='true', ZOOM_PHONE_REVIEWER_IDS='reviewer'),
                        patch.object(personal, 'GRANT', self.grant),
                        patch('app.zoom_phone.channel_target', return_value=self.target),
                        patch('app.main.base_operations', return_value=self.store),
                        patch.object(zoom_phone_media, 'get_media', side_effect=self.member_media)):
            context.start()
            self.addCleanup(context.stop)

    def scopes(self, *scopes):
        personal.set_session(self.target, 'summary-test-member',
                             ' '.join((personal.HISTORY, *scopes)), self.now+200, self.now, path=self.grant)

    def save_history(self, *extra):
        self.store._atomic(zoom_user_history.key(self.target),
                           lambda _: (dict(synced_at=self.now, rows=[self.row, *extra]), None))

    def member_media(self, record, kind, byte_range=None, *, member_token=None):
        self.assertEqual((record, kind, byte_range, member_token),
                         ({'transcript_file': 'recording'}, 'transcript', None, 'summary-test-member'))
        return self.data

    def download(self):
        return personal.read_transcript_for_worker(self.store, self.target, self.row['key'])

    async def test_worker_persists_and_reuses_but_different_revision_is_pending(self):
        self.assertTrue(await summary.process(self.store, None, self.target, self.model))
        source = self.download()
        expected = summary.summary_for(self.store, source)
        self.assertEqual(expected['state'], 'ready')
        self.assertEqual(self.model.calls, 1)
        self.assertFalse(await summary.process(self.store, None, self.target, self.model))
        reopened = OperationsStore('sqlite', self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(summary.summary_for(reopened, source), expected)
        self.assertFalse(await summary.generate(reopened, None, source, self.model))
        self.assertEqual(self.model.calls, 1)
        self.assertNotEqual(expected['caller_number'], expected['contacts'][2]['value'])
        self.data['text'] += '\nThank you.'
        self.assertEqual(summary.summary_for(reopened, self.download())['state'], 'pending')
        self.assertNotIn('text', self.store.get(summary.summary_key(source)))
        self.assertEqual(self.store.get(summary.source_version_key(source))['text'], '\n'.join(TRANSCRIPT))
        reviewer = {'id':'reviewer', 'role':'staff'}
        with patch.object(zoom_phone_media, 'get_media', side_effect=AssertionError('cache must never use Zoom')):
            for _ in range(2):
                saved = summary.cached_transcript(self.row['key'], reviewer)
                self.assertEqual(saved['summary'], expected)
                self.assertEqual(saved['text'], '\n'.join(TRANSCRIPT))
            with patch('app.main.base_operations', return_value=reopened):
                self.assertEqual(summary.cached_transcript(self.row['key'], reviewer)['text'], '\n'.join(TRANSCRIPT))
        with self.assertRaises(HTTPException):
            summary.cached_transcript(self.row['key'], {'id':'other','role':'admin'})

    async def test_parallel_claim_and_revocation_during_generation(self):
        started = asyncio.Event()
        release = asyncio.Event()
        source = self.download()
        model = self.model
        class Slow:
            async def generate_with_tools(self, **kwargs):
                started.set()
                await release.wait()
                return await model.generate_with_tools(**kwargs)
        first = asyncio.create_task(summary.generate(self.store, None, source, Slow()))
        await started.wait()
        self.assertFalse(await summary.generate(self.store, None, source, self.model))
        self.scopes(personal.AUDIO)
        release.set()
        self.assertFalse(await first)
        self.assertEqual(self.model.calls, 1)
        self.assertEqual(summary.summary_for(self.store, source)['state'], 'pending')
        with self.assertRaises(HTTPException) as denied:
            self.download()
        self.assertEqual(denied.exception.status_code, 403)
        self.assertFalse(await summary.process(self.store, None, self.target, self.model))

    async def test_no_recording_no_probe_and_zoom_denial_does_not_generate(self):
        self.row.update(recording_id='', result='未接')
        self.save_history()
        self.assertFalse(await summary.process(self.store, None, self.target, self.model))
        self.row.update(recording_id='recording', result='已接')
        self.save_history()
        with patch.object(zoom_phone_media, 'get_media', side_effect=HTTPException(403)):
            self.assertFalse(await summary.process(self.store, None, self.target, self.model))
        self.assertEqual(self.model.calls, 0)

    async def test_cache_fails_closed_on_acl_generation_and_staleness(self):
        await summary.process(self.store, None, self.target, self.model)
        reviewer = {'id':'reviewer','role':'staff'}
        self.assertEqual(summary.cached_transcript(self.row['key'], reviewer)['state'], 'ready')
        source = self.download()
        cache_key = summary.source_state_key(*source['member_source'])
        state = self.store.get(cache_key)
        self.store._atomic(cache_key, lambda _: ({**state, 'checked': time.time()-601}, None))
        self.assertEqual(summary.cached_transcript(self.row['key'], reviewer), {'state':'pending'})
        self.store._atomic(cache_key, lambda _: (state, None))
        from app.zoom_phone import recording_key
        rec = recording_key(self.target, self.row['recording_id'])
        self.store._atomic(rec, lambda _: ({'revocation_seq': 1}, None))
        self.assertEqual(summary.cached_transcript(self.row['key'], reviewer), {'state':'pending'})
        self.store._atomic(rec, lambda _: ({'owner_denied': True}, None))
        with self.assertRaises(HTTPException) as failure:
            summary.cached_transcript(self.row['key'], reviewer)
        self.assertEqual(failure.exception.status_code, 403)

    async def test_owner_detail_denial_invalidates_transcript_even_after_local_flag_clears(self):
        self.scopes(personal.TEXT, personal.AUDIO)
        await summary.process(self.store, None, self.target, self.model)
        reviewer = {'id':'reviewer','role':'staff'}
        self.assertEqual(summary.cached_transcript(self.row['key'], reviewer)['state'], 'ready')
        grant = personal.session(self.target, time.time())
        with patch.object(personal, 'check_detail', return_value={'state':'restricted','owner_denied':True}):
            personal.resource_proof(None, self.store, self.target, grant, self.row, 'recording', kind='audio')
        from app.zoom_phone import recording_key
        key = recording_key(self.target, 'recording')
        self.store._atomic(key, lambda old: ({**old, 'owner_denied': False, 'restricted': False}, None))
        self.assertEqual(summary.cached_transcript(self.row['key'], reviewer), {'state':'pending'})

    def test_parse_verifies_original_quotes_contact_values_and_timing(self):
        source = self.download()
        raw = deepcopy(SECTIONS)
        raw['commitments'][0]['timezone'] = 'Pacific time'
        raw['contacts'][2]['value'] = '+1 999-555-9999'
        draft = summary.parse(json.dumps(raw), source)
        self.assertNotIn('timezone', draft['commitments'][0])
        self.assertEqual(draft['commitments'][0]['seconds'], 16)
        self.assertEqual(draft['contacts'][2]['value'], '')
        self.assertTrue(draft['contacts'][2]['uncertain'])
        raw['checks'][0]['quote'] = 'This quote was fabricated'
        with self.assertRaisesRegex(ValueError, 'does not match'):
            summary.parse(json.dumps(raw), source)

    def test_provider_omitting_optional_uncertainty_is_conservative(self):
        raw = deepcopy(SECTIONS)
        for item in raw['contacts']:
            del item['uncertain']
        contacts = summary.parse(json.dumps(raw), self.download())['contacts']
        self.assertTrue(contacts[0]['uncertain'])
        self.assertTrue(contacts[1]['uncertain'])
        self.assertEqual(contacts[2]['value'], '+1 202-555-0146')
        self.assertFalse(contacts[2]['uncertain'])

    def saved_original(self, row):
        source = {**self.data, 'member_source': (self.target, row['key'], row, row['recording_id'])}
        summary.save_source(self.store, source, summary.access_basis(self.store, *source['member_source']))
        return source

    def set_summary(self, version, status):
        row = {'kind': 'zoom802_call_summary', 'status': status, 'attempt': 3, 'available_at': 0}
        if status == 'ready':
            row['summary'] = {'requests': []}
        self.store._atomic(version, lambda _: (row, None))

    async def test_retry_one_of_45_preserves_originals_and_other_summaries(self):
        rows = [{**self.row, 'key': 'zoom_history_'+f'{i:064x}', 'call_id': f'c{i}',
                 'call_element_id': f'e{i}', 'recording_id': f'r{i}'} for i in range(45)]
        self.row = rows[0]
        self.save_history(*rows[1:])
        targets = []
        with patch.object(zoom_phone_media, 'get_media', side_effect=AssertionError('repair called Zoom')) as media:
            for i,row in enumerate(rows):
                version = summary.summary_key(self.saved_original(row))
                self.set_summary(version, 'ready' if i < 35 else 'failed')
                targets.append(version)
            self.store._atomic('manual-fixture', lambda _: ({'note': 'manual input'}, None))
            before = dict(self.store._conn.execute('SELECT key, data FROM operations'))
            plan = zoom_summary_repair.plan_one(self.store, self.target)
            self.assertEqual((plan['status'], plan['summary_key'], plan['expected_attempt']),
                             ('eligible', targets[35], 3))
            args = (self.store, None, self.target, plan['history_key'], plan['summary_key'], 3)
            results = await asyncio.gather(*(zoom_summary_repair.run_one(*args, plan['operation_id'],
                                            provider=self.model) for _ in range(2)))
            self.assertIn('ready', {r['status'] for r in results})
            self.assertEqual(self.model.calls, 1)
            after = dict(self.store._conn.execute('SELECT key, data FROM operations'))
            self.assertEqual(set(after), set(before))
            self.assertEqual({key for key in before if before[key] != after[key]}, {targets[35]})
            self.assertEqual(self.store.get(targets[35])['diagnostics'][-1]['mode'], 'repair')
            next_plan = zoom_summary_repair.plan_one(self.store, self.target)
            self.assertEqual(next_plan['summary_key'], targets[36])
            media.assert_not_called()

    async def test_repair_revalidates_current_authorization_and_exact_version(self):
        source = self.saved_original(self.row)
        version = summary.summary_key(source)
        self.set_summary(version, 'failed')
        with patch.object(zoom_phone_media, 'get_media', side_effect=AssertionError('repair called Zoom')):
            args = (self.store, None, self.target, self.row['key'])
            stale = await zoom_summary_repair.run_one(*args, 'incorrect', 3, uuid.uuid4().hex, provider=self.model)
            self.assertEqual(stale['status'], 'source_changed_or_unavailable')
            entered, release = asyncio.Event(), asyncio.Event()
            class Slow:
                async def generate_with_tools(inner, **kwargs):
                    entered.set()
                    await release.wait()
                    return await self.model.generate_with_tools(**kwargs)
            task = asyncio.create_task(zoom_summary_repair.run_one(
                *args, version, 3, uuid.uuid4().hex, provider=Slow()))
            await entered.wait()
            self.scopes(personal.AUDIO)
            release.set()
            finished = await task
            self.assertEqual(finished['status'], 'failed')
            self.assertEqual(finished['diagnostic']['stage'], 'authorize_result')
            self.assertEqual(finished['diagnostic']['http_status'], 403)
            self.assertIsNone(self.store.get(version).get('summary'))
            self.assertEqual(self.store.get(summary.source_version_key(source))['text'], source['text'])

    async def test_failed_repair_is_terminal_and_can_be_replayed_safely(self):
        source = self.saved_original(self.row)
        version = summary.summary_key(source)
        self.set_summary(version, 'failed')
        called = []
        class Broken:
            async def generate_with_tools(_, **kwargs):
                called.append(True)
                llm_providers._record_http_status(200)
                return SimpleNamespace(raw_text='BODY-MUST-NOT-LOG not JSON')
        args = (self.store, None, self.target, self.row['key'], version, 3)
        operation = uuid.uuid4().hex
        with self.assertLogs('app.zoom_call_summary', level='INFO') as logs:
            first = await zoom_summary_repair.run_one(*args, operation, provider=Broken())
        replay = await zoom_summary_repair.run_one(*args, operation, provider=Broken())
        stale_attempt = await zoom_summary_repair.run_one(*args, uuid.uuid4().hex, provider=Broken())
        self.assertEqual(first, replay)
        self.assertEqual(stale_attempt['status'], 'not_claimed')
        self.assertFalse(await summary.generate(self.store, None, source, Broken()))
        self.assertEqual(called, [True])
        self.assertEqual(first['status'], 'failed')
        self.assertEqual(first['diagnostic']['stage'], 'output_validate')
        self.assertEqual(first['diagnostic']['reason'], 'invalid_json')
        self.assertEqual(first['diagnostic']['http_status'], 200)
        self.assertNotIn('BODY-MUST-NOT-LOG', str(logs.output))
        self.assertNotIn('BODY-MUST-NOT-LOG', json.dumps(self.store.get(version)))

    async def test_diagnostics_separate_transport_http_envelope_and_evidence(self):
        malformed = deepcopy(SECTIONS)
        malformed['checks'][0]['quote'] = 'MUST-NOT-LOG fake quote'
        scenarios = [
            (None, TimeoutError('MUST-NOT-LOG'), 'model_request', 'timeout'),
            (None, httpx.ConnectError('MUST-NOT-LOG'), 'model_request', 'transport'),
            (429, RuntimeError('MUST-NOT-LOG'), 'model_request', 'provider_http'),
            (200, llm_providers.LLMResponseError('MUST-NOT-LOG'), 'model_response', 'provider_envelope'),
            (200, json.dumps(malformed), 'output_validate', 'evidence_mismatch'),
        ]
        for i, (status, outcome, stage, reason) in enumerate(scenarios):
            with self.subTest(reason=reason):
                class Broken:
                    async def generate_with_tools(_, **kwargs):
                        if status is not None:
                            llm_providers._record_http_status(status)
                        if isinstance(outcome, Exception):
                            raise outcome
                        return SimpleNamespace(raw_text=outcome)
                source = self.download()
                source['text'] += f'\nCase {i}'
                with self.assertLogs('app.zoom_call_summary', level='INFO') as logs:
                    self.assertFalse(await summary.generate(self.store, None, source, Broken()))
                diagnostic = self.store.get(summary.summary_key(source))['diagnostics'][-1]
                self.assertEqual((diagnostic['stage'], diagnostic['reason'], diagnostic.get('http_status')),
                                 (stage, reason, status))
                self.assertNotIn('MUST-NOT-LOG', str(logs.output))

    async def test_http_status_observation_uses_transport_not_response_text(self):
        async_client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda _: httpx.Response(503, text='MUST-NOT-LOG'))
        with patch.object(httpx, 'AsyncClient', side_effect=lambda **kwargs:
                          async_client(transport=transport, **kwargs)):
            with llm_providers.capture_http_statuses() as observed:
                with self.assertRaises(RuntimeError):
                    await llm_providers._post_json('https://fixture.invalid', {}, {})
            self.assertEqual(observed, [503])
            with llm_providers.capture_http_statuses() as new_observation:
                self.assertEqual(new_observation, [])

    def test_only_documented_unit_shapes_yield_audio_position(self):
        text, cues = zoom_phone_media.transcript_lines({'segments': [
            {'text': 'First line', 'start_time_ms': 2400},
            {'text': 'Next line', 'start_time': '00:02:03.500'},
            {'text': 'Offset unknown', 'start_time': 17},
        ]})
        self.assertEqual(text, 'First line\nNext line\nOffset unknown')
        self.assertEqual(cues, {'1': 2.4, '2': 123.5})
