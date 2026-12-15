"""Local turn assessments; all bodies and timestamps are synthetic."""
import unittest
from datetime import datetime, timezone

from app.mail_priority import fields
from app.turn_priority import HOUR, POLICY, best_deadline, evaluate, hazards, outstanding_windows


BASE = int(datetime(2026, 12, 9, 10, tzinfo=timezone.utc).timestamp() * 1000)
DATE = 'Wed, 9 Dec 2026 10:00:00 +0000'


def turn(body, staff=False):
    return dict(body=body, role='support' if staff else 'customer', date=DATE, received_ms=BASE)


def rate(body, previous=(), title='', now=BASE):
    return evaluate([*previous, turn(body)], body, title, 'general', 1, now_ms=now)


class TurnEvidence(unittest.TestCase):
    def test_present_fire_after_past_event_in_chinese(self):
        for text in ('昨天维修后，设备现在起火了', '昨天冒烟，机器现在又起火了'):
            for body, title in ((text, ''), ('', text)):
                with self.subTest(body=body, title=title):
                    result = rate(body, title=title)
                    self.assertEqual((result['priority_safety'], result['priority'], result['priority_fire']),
                                     ('active', 5, True))

    def test_yesterday_dates_the_plug_in_but_not_todays_fire(self):
        for body, expected in (
            ('It sparked when I plugged it in yesterday.', ('history', 3, False)),
            ('Flames are coming out of the battery after I charged it yesterday.', ('active', 5, True)),
            ('Flames were coming out of the battery after I charged it yesterday.', ('history', 3, False)),
            ('My speaker is on fire today after it stopped charging yesterday.', ('active', 5, True)),
        ):
            with self.subTest(body=body):
                result = rate(body)
                self.assertEqual((result['priority_safety'], result['priority'], result['priority_fire']), expected)

    def test_yesterday_can_date_charging_or_the_heat_itself(self):
        for body, expected in (
            ('The battery is dangerously hot after I charged it yesterday.', ('active', 5)),
            ('The battery was dangerously hot yesterday.', ('history', 3)),
        ):
            with self.subTest(body=body):
                result = rate(body)
                self.assertEqual((result['priority_safety'], result['priority']), expected)

    def test_no_flames_does_not_negate_subject_explosion(self):
        result = rate('No flames. What should I do?', title='Battery exploded')
        self.assertEqual((result['priority_safety'], result['priority']), ('active', 5))
        self.assertIs(result['priority_fire'], True)

    def test_only_unqualified_denial_retires_subject_fire(self):
        for title, body, expected in (
            ('Charger is on fire', 'No flames from the speaker, only from the charger.', ('active', 5, True)),
            ('Battery on fire', 'No flames anymore.', ('none', 2, False)),
        ):
            with self.subTest(title=title, body=body):
                result = rate(body, title=title)
                self.assertEqual((result['priority_safety'], result['priority'], result['priority_fire']), expected)

    def test_body_only_suppresses_the_matching_subject_hazard(self):
        for body, expected in (
            ('It smoked yesterday.', ('active', 5, True)),
            ('No longer on fire.', ('none', 3, False)),  # "no longer" still matches the impact rule.
            ('It caught fire yesterday.', ('history', 3, False)),
        ):
            with self.subTest(body=body):
                result = rate(body, title='Charger is on fire')
                self.assertEqual((result['priority_safety'], result['priority'], result['priority_fire']), expected)

    def test_active_fire_is_not_masked_by_another_clauses_past_cue(self):
        for body, historical in (
            ('My speaker is on fire today after charging yesterday.', False),
            ('It is on fire now after the plug sparked last week.', True),
            ('It was smoking yesterday, on fire today.', True),
            ('It smoked last week and is on fire now.', True),
            ('It is on fire now while yesterday it only sparked.', True),
            ('It is on fire today after charging last night.', False),
        ):
            with self.subTest(body=body):
                self.assertEqual(hazards(body), (True, historical, True))
                result = rate(body)
                self.assertEqual((result['priority'], result['priority_safety']), (5, 'active'))

    def test_historical_hazard_stays_historical_after_reported_recovery(self):
        for body in (
            'Yesterday it got hot; no issues today.',
            'It got hot yesterday; no issues today.',
            'It caught fire last week, works fine now.',
            'Yesterday, it smoked and it works fine now.',
            'Yesterday it smoked and works fine now.',
            'It used to spark while charging.',
            'It sparked again yesterday following the repair.',
            'It sparked following yesterday’s repair.',
        ):
            with self.subTest(body=body):
                self.assertEqual(hazards(body), (False, True, False))
                self.assertEqual(rate(body)['priority_safety'], 'history')

    def test_current_hazard_after_past_repair_stays_active(self):
        for body in (
            'The speaker is smoking again today following yesterday’s repair.',
            'The speaker is smoking today following the repair yesterday.',
            'The speaker is smoking now following yesterday’s repair.',
            'The speaker is smoking now as previously reported.',
        ):
            with self.subTest(body=body):
                self.assertEqual(hazards(body), (True, False, False))
                result = rate(body)
                self.assertEqual((result['priority'], result['priority_safety']), (5, 'active'))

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

    def test_earlier_reply_deadline_does_not_mask_shipping_cutoff(self):
        result = rate('Please reply within 10 minutes. Please cancel my order before it ships. '
                      'The warehouse confirmed it will ship in 30 minutes.')
        reply = ('reply', BASE + 10 * 60000, None, False)
        cutoff = ('dispatch', BASE + 30 * 60000, None, True)
        windows = result['priority_deadlines']
        self.assertIn(reply, windows)
        self.assertIn(cutoff, windows)
        self.assertEqual(best_deadline(result['priority_code'], windows, BASE), ('last_chance', cutoff))
        self.assertEqual((result['priority'], result['priority_reason'], result['priority_action']),
                         POLICY['last_chance'])
        self.assertEqual(result['priority_deadline_ms'], cutoff[1])
        summary = dict(result, priority_message_id='m')
        for minutes in (0, 15):
            with self.subTest(minutes=minutes):
                row = fields(summary, 'm', BASE + minutes * 60000)
                self.assertEqual((row['business_priority'], row['priority_reason'], row['priority_action']),
                                 POLICY['last_chance'])
                self.assertEqual((row['priority_deadline_kind'], row['priority_deadline_ms']), cutoff[:2])

    def test_irreversible_return_beats_earlier_deadline_of_same_kind(self):
        prior = [turn('My deadline is in 10 minutes.'), turn('My return deadline is in 30 minutes.')]
        latest = 'Any update?'
        due = ('other', BASE + 10 * 60000, None, False)
        cutoff = ('other', BASE + 30 * 60000, None, True)
        windows = outstanding_windows(latest, turn(latest), prior, reminder=True, waiting=True)
        self.assertCountEqual(windows, [due, cutoff])
        result = rate(latest, prior)
        code = result['priority_code']
        self.assertEqual(best_deadline(code, [due], BASE), ('due', due))
        self.assertEqual(best_deadline(code, windows, BASE), ('last_chance', cutoff))
        self.assertEqual(result['priority'], 5)
        self.assertEqual(result['priority_reason'], POLICY['last_chance'][1])
        self.assertEqual(result['priority_deadline_ms'], cutoff[1])

    def test_empty_windows_preserve_legacy_exact_and_day_only_deadlines(self):
        summary = dict(rate('Which cable should I use?'), priority_message_id='m', priority_deadlines=[])
        for due, day_end, policy in (
            (BASE + HOUR, None, 'last_chance'),
            (None, BASE + 14 * HOUR, 'due'),
            (None, None, 'routine'),
        ):
            with self.subTest(due=due, day_end=day_end):
                row = fields(dict(summary, priority_deadline_ms=due, priority_day_end_ms=day_end,
                                  priority_irreversible=True), 'm', BASE)
                self.assertEqual((row['business_priority'], row['priority_reason'], row['priority_action']),
                                 POLICY[policy])
                self.assertEqual((row['priority_deadline_ms'], row['priority_day_end_ms']), (due, day_end))

    def test_unrelated_duration_is_not_a_deadline(self):
        self.assertIsNone(rate('I paid by card. I tested the unit in two hours.')['priority_deadline_ms'])

    def test_manual_queue_priority_preserves_active_safety_and_message_scope(self):
        result=rate('The charger is sparking now.')
        result.update(priority_message_id='m',priority_override=dict(message_id='m',priority=3,revision='v',reason='人工核对'))
        row=fields(result,'m',BASE)
        self.assertEqual((row['business_priority'],row['priority_automatic'],row['priority_safety']), (3,5,'active'))
        self.assertIsNone(fields(result,'next',BASE)['business_priority'])
