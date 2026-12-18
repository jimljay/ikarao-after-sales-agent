"""Stand-alone campaign scoring and draft protection with synthetic data only."""
import asyncio
import json
import sqlite3
import unittest
import zlib
from unittest.mock import patch

from app import main
from app.mail_outreach import campaign_only
from app.mail_priority import fields, projection
from scripts.reconcile_mail_outreach import reconcile
import test_case_sop_runner as runner_fixture


BOX = 'staff@example.test'
BRAND = 'customer-care@example.test'
SUBJECT = 'Invitation to our seasonal event'
NEWS = ('Join our creator campaign! Claim your exclusive VIP rewards before December 31. '
        'Join now to unlock rewards. Unsubscribe.')
GIFT = ('Are you enjoying your device? We invite you to join our customer appreciation program.')
TIME = 1800000000000


def turn(sender=BRAND, body=GIFT, mid='m', **extra):
    return dict(sender=sender, body=body, id=mid, subject=SUBJECT, received_ms=TIME,
                role='customer', **extra)


def view(*turns):
    return dict(subject=SUBJECT, turns=list(turns))


class CampaignPolicy(unittest.TestCase):
    def setUp(self):
        guard = patch.dict('os.environ', {'SUPPORT_EMAIL': BRAND})
        guard.start()
        self.addCleanup(guard.stop)

    def test_campaign_roles_and_evidence(self):
        for current in (turn(), turn('news@example.test', NEWS)):
            summary = dict(reply_state='pending', latest_customer_message_id='m')
            summary.update(projection(view(current), summary, BOX))
            with self.subTest(sender=current['sender']):
                self.assertEqual(fields(summary,'m',TIME)['business_priority'],1)
                summary['ad_decision']=dict(mid='m',key=summary['ad_input'],status='ready',kind='pure_promotion')
                self.assertEqual(fields(summary, 'm', TIME+30*86400000)['business_priority'], 1)
        self.assertFalse(campaign_only(view(turn('other@example.test')), BOX))
        self.assertFalse(campaign_only(view(turn(BRAND, 'Could you approve a refund?')), BOX))

    def test_customer_evidence_precedes_marketing(self):
        for snapshot in (
            view(turn(), turn('buyer@example.test', 'My speaker stopped working.', 'reply')),
            view(turn('buyer@example.test', 'Please check my order.', 'older'), turn()),
            view(turn('news@example.test', NEWS + ' But I was charged twice for my order.')),
            view(turn('buyer@example.test', 'Mi altavoz falla.\n' + NEWS)),
            view({**turn(), 'subject':'Fw: ' + SUBJECT}),
            view({**turn(), 'subject':'My microphone is broken'}),
            view(turn(body=GIFT + ' My device is smoking right now.')),
            {**view(turn()), '_audience_changed':True},
            view(turn(truncated=True)),
        ):
            with self.subTest(subject=snapshot['turns'][-1]['subject']):
                self.assertFalse(campaign_only(snapshot, BOX))

    def test_recalculation_preserves_manual_drafts_and_other_mailboxes(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('create table mail_threads(mailbox,id,state,recent,summary,snapshot,updated,latest_ms)')
        for box, state, recent, manual, current in (
            (BOX, 'pending', 1, False, turn()),
            ('manual@example.test', 'pending', 1, True, turn()),
            ('other@example.test', 'pending', 1, False, turn('buyer@example.test','I need help.')),
            ('archived@example.test', 'pending', 0, False, turn()),
            ('replied@example.test', 'replied', 1, False, turn()),
        ):
            summary = dict(reply_state=state, latest_customer_message_id='m', business_priority=4,
                           has_agent_draft=True, draft_id='saved', custom_field='keep')
            if manual:
                summary['priority_override'] = dict(message_id='m',priority=5,reason='human')
            db.execute('insert into mail_threads values(?,?,?,?,?,?,?,?)',
                       (box,'same-thread-id',state,recent,json.dumps(summary),
                        zlib.compress(json.dumps(view(current)).encode()),1,TIME))
        db.commit()
        def rows():
            return dict(db.execute('select mailbox,summary from mail_threads'))
        before = rows()
        self.assertEqual(reconcile(db)['eligible'], 3)
        self.assertEqual(before, rows())
        self.assertEqual(reconcile(db, apply=True)['prepared'], 3)
        after = rows()
        for box in before:
            old,new=json.loads(before[box]),json.loads(after[box])
            self.assertEqual(old,{k:v for k,v in new.items() if k not in ('ad_input','ad_prior_key')})
        fixed = json.loads(after[BOX])
        self.assertEqual((fixed['business_priority'],fixed['draft_id'],fixed['custom_field']), (4,'saved','keep'))
        self.assertFalse(reconcile(db, apply=True))
        self.assertEqual(after, rows())


class CampaignDraft(unittest.TestCase):
    setUp = runner_fixture.SelectedProcedure.setUp
    tearDown = runner_fixture.SelectedProcedure.tearDown
    setup_ticket = runner_fixture.SelectedProcedure.setup_ticket
    ready = runner_fixture.SelectedProcedure.ready

    def test_platform_campaign_new_draft_and_rewrite_are_advisory(self):
        from unittest.mock import AsyncMock
        self.setup_ticket(NEWS, SUBJECT)
        self.agent.mail_intake=AsyncMock(return_value='pure_promotion')
        result = asyncio.run(main.handle_thread('t1'))
        self.assertTrue(result.get('suggested_no_reply'), result)
        self.assertEqual(result['action'], 'needs_manual')
        self.assertEqual(self.gmail.created, [])
        self.assertEqual(runner_fixture.SelectedProcedure.rewrite(self).status_code, 409)
        self.assertEqual(self.calls, [])
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_reopen_does_not_enqueue_or_replace_an_existing_draft(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from app import review_routes

        thread = {**view(turn('news@example.test', NEWS)), 'thread_id':'campaign',
                  'latest_rfc_id':'<campaign@example.test>', 'thread_revision':'v1'}
        saved = {'thread_id':'campaign', 'parent_rfc_id':'<campaign@example.test>', 'reply_body':'Existing hand-written reply'}
        async def check():
            with (patch('app.mail_sync.store', return_value=SimpleNamespace(get=lambda tid:thread)),
                  patch('app.mail_ad_gate.already_confirmed',return_value=True),
                  patch.object(review_routes, 'start_selected_job') as start,
                  patch.object(review_routes, 'draft_details', AsyncMock(return_value=saved))):
                for existing, status in ((None, 'paused'), (None, 'paused'), (saved, 'ready')):
                    with patch.object(review_routes, 'gmail', AsyncMock(return_value=existing)):
                        response = await review_routes.prepare_reply(
                            'campaign', review_routes.AutoDraftConsent(confirmed=True))
                        self.assertEqual(response['status'], status)
                        if existing:
                            self.assertEqual(response['draft'], saved)
                        else:
                            self.assertIsNone(response['job_id'])
                start.assert_not_called()
        asyncio.run(check())
