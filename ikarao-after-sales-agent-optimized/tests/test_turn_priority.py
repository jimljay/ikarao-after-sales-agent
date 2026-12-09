"""Local turn assessments; all bodies and timestamps are synthetic."""
import unittest
from datetime import datetime, timezone

from app.mail_priority import fields
from app.turn_priority import HOUR, evaluate


BASE = int(datetime(2026, 12, 9, 10, tzinfo=timezone.utc).timestamp() * 1000)
DATE = 'Wed, 9 Dec 2026 10:00:00 +0000'


def turn(body, staff=False):
    return dict(body=body, role='support' if staff else 'customer', date=DATE, received_ms=BASE)


def rate(body, previous=(), title='', now=BASE):
    return evaluate([*previous, turn(body)], body, title, 'general', 1, now_ms=now)


class TurnEvidence(unittest.TestCase):
    def test_past_event_and_current_wait_are_separate(self):
        waiting=rate("I'm still waiting for the return label after last week's spark.")
        self.assertEqual((waiting['priority'],waiting['priority_safety']), (3,'history'))
        self.assertTrue(waiting['priority_transport'])
        current=rate("Last week the plug sparked, but it is sparking again.")
        self.assertEqual(current['priority'],5)

    def test_separate_question_after_confirmed_safe_return(self):
        result=rate('How do I change the language?', [
            turn('Last week the old unit sparked.'),
            turn('The old unit was collected and the replacement works now.')],
            title='Re: The old charging port sparked')
        self.assertEqual((result['priority'],result['priority_safety']), (2,'history'))
        self.assertFalse(result['priority_transport'])

    def test_subject_and_signature(self):
        self.assertEqual(rate('',title='充电口正在冒火花')['priority'],5)
        self.assertIsNone(rate('',title='Re: case number')['priority'])
        self.assertEqual(rate('Do you have a manual?\n-- \nSmoke and Fire Company')['priority'],2)

    def test_resolved_one_goal_does_not_close_remaining_core_failure(self):
        result=rate("The microphone works now. The speaker has no sound.")
        self.assertEqual(result['priority'],3)

    def test_known_troubleshooting_effort_and_impact(self):
        self.assertEqual(rate("I still cannot use the speaker.",[turn("I reset it and tested again.")])['priority'],4)
        self.assertEqual(rate("I cannot use the speaker.")['priority'],3)

    def test_day_only_company_commitment_no_invented_clock(self):
        previous=[turn("We will send the label by tomorrow.",True)]
        latest='Still waiting for the label.'
        on_time=rate(latest,previous)
        late=rate(latest,previous,now=BASE+48*HOUR)
        self.assertIsNone(on_time['priority_deadline_ms'])
        self.assertEqual([on_time['priority'],late['priority']], [4,4])
        self.assertIn('已过',late['priority_reason'])
        self.assertIsNone(rate('How do I charge the microphone?',previous)['priority_day_end_ms'])

    def test_reminder_preserves_irreversible_deadline_without_model(self):
        prior=turn('My appeal deadline is in two hours.')
        r=rate('Any update?', [prior],now=BASE+90*60000)
        self.assertEqual(r['priority'],5)
        summary={**r,'priority_message_id':'current'}
        self.assertEqual(fields(summary,'current',BASE)['business_priority'],4)
        self.assertEqual(fields(summary,'current',BASE+3*HOUR)['business_priority'],4)
        self.assertEqual(fields(summary,'current',BASE+3*HOUR)['priority_reason'],rate('Any update?', [prior],now=BASE+3*HOUR)['priority_reason'])

    def test_unrelated_duration_is_not_a_deadline(self):
        self.assertIsNone(rate('I paid by card. I tested the unit in two hours.')['priority_deadline_ms'])

    def test_manual_queue_priority_preserves_active_safety_and_message_scope(self):
        result=rate('The charger is sparking now.')
        result.update(priority_message_id='m',priority_override=dict(message_id='m',priority=3,revision='v',reason='人工核对'))
        row=fields(result,'m',BASE)
        self.assertEqual((row['business_priority'],row['priority_automatic'],row['priority_safety']), (3,5,'active'))
        self.assertIsNone(fields(result,'next',BASE)['business_priority'])
