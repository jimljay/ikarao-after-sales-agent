"""Delivery estimates and time-limited order changes use the normal inbox projection."""
import unittest

from test_inbox_priority_language_v3 import at, msg, snapshot


class ShippingPriority(unittest.TestCase):
    def test_address_and_eta(self):
        for body, score in (
            ('I need to get the address changed before it ships. Please call me ASAP.', 4),
            ('Which warehouse and carrier will you use? I would like to know whether delivery '
             'to my city is expected before\n   Christmas.', 2),
            ('If my order has not shipped yet, please cancel it.', 4),
            ('发货前请帮我更正收货地址。', 4),
            ('Please intercept the package before dispatch.', 4),
            ('Which carrier should I use to return it? Please call me ASAP.', 2),
            ('Do not cancel my order before it ships. Which carrier do you use?', 2),
            ('It already shipped. Can you change the address before it ships?', 2),
            ('Would delivery before tomorrow be possible?', 2),
            ('Will it arrive before Christmas? I need it for my wedding tomorrow.', 4),
            ('Will it arrive before Christmas? Please reply within 24 hours.', 4),
        ):
            with self.subTest(body=body):
                self.assertEqual(at(snapshot(msg(body)), 0)['business_priority'], score)

    def test_cutoff_must_be_known(self):
        action = 'Please cancel my order before it ships. '
        for status, expected in (
            ('The warehouse confirmed it will ship in 30 minutes.', 5),
            ('I think it will ship in 30 minutes.', 4),
            ('Please call me within 30 minutes.', 4),
            ('When will it ship?', 4),
        ):
            with self.subTest(status=status):
                s = snapshot(msg(action + status))
                self.assertEqual(at(s, 0)['business_priority'], expected)

    def test_prior_dispatch_confirmation_uses_original_time(self):
        confirmation = 'The warehouse confirmed that your order will ship in 30 minutes.'
        action = 'Please change my shipping address before it ships.'
        s = snapshot(msg(confirmation, 0, 'support'), msg(action, 0.25))
        self.assertEqual(at(s, 0.25)['business_priority'], 5)
        s = snapshot(msg(confirmation, 0, 'support'), msg(action, 3))
        self.assertEqual(at(s, 3)['business_priority'], 4)
        s = snapshot(msg(confirmation, 0, 'support'), msg('A different order: '+action, 0.25))
        self.assertEqual(at(s, 0.25)['business_priority'], 4)

    def test_unanswered_reminder_and_independent_next_turn(self):
        action = 'Please change my delivery address before dispatch.'
        self.assertEqual(at(snapshot(msg(action), msg('Any update?', 1)), 2)['business_priority'], 4)
        after = snapshot(msg(action), msg('We corrected the address as requested.', 1, 'support'),
                         msg('Which carrier will deliver the package?', 2))
        self.assertEqual(at(after, 2)['business_priority'], 2)
        for body, initial in [(action, 4), ('Will it arrive by Christmas?', 2)]:
            s = snapshot(msg(body))
            self.assertEqual(at(s, 0)['business_priority'], initial)
            self.assertEqual(at(s, 73)['business_priority'], 5)
            s['priority_override'] = {'message_id':s['latest_customer_message_id'],
                                      'priority':3,'reason':'Staff review'}
            self.assertEqual(at(s, 73)['business_priority'], 3)
