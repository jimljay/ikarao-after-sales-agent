"""Historical profile rebuilding must not block current customer edits."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import customer_profiles as profiles
from app.profile_records import normalize
from app.workbench_features import FeatureStore


class ProfileWriteContention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = FeatureStore(Path(self.tmp.name) / 'features.db', 'support@example.com')

    def tearDown(self):
        self.tmp.cleanup()

    def run_delayed_merge(self, write):
        entered = threading.Event()
        release = threading.Event()
        done = threading.Event()
        errors = []
        original = profiles._upgrade
        paused = []
        def slow(value):
            if threading.current_thread().name == 'profile-preparer' and not paused:
                paused.append(True)
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('Test did not release profile preparation')
            return original(value)
        def merge():
            try:
                profiles.merge_customer(self.store, 'buyer@example.com', [
                    {'field': 'phone', 'value': '+1 555 000 1111', 'message_id': 'm1',
                     'thread_id': 't1', 'method': 'customer_mail'}], 't1')
            except Exception as error:
                errors.append(error)
        def writer():
            try:
                write()
                done.set()
            except Exception as error:
                errors.append(error)
        with patch('app.customer_profiles._upgrade', side_effect=slow):
            preparer = threading.Thread(target=merge, name='profile-preparer')
            preparer.start()
            self.assertTrue(entered.wait(2))
            writing = threading.Thread(target=writer)
            writing.start()
            try:
                self.assertTrue(done.wait(1), 'Slow historical preparation held the SQLite write lock')
            finally:
                release.set()
                preparer.join(5)
                writing.join(5)
        self.assertFalse(preparer.is_alive())
        self.assertFalse(writing.is_alive())
        self.assertEqual(errors, [])

    def test_unrelated_customer_save_completes_during_slow_rebuilding(self):
        self.run_delayed_merge(lambda: self.store.put_customer(
            'other@example.com', {'fields': {'name': 'Other synthetic customer'}, 'purchases': []}, 0))
        self.assertEqual(self.store.customer('other@example.com')['fields']['name'], 'Other synthetic customer')

    def test_same_customer_manual_edit_is_preserved_when_background_commit_retries(self):
        self.run_delayed_merge(lambda: profiles.manual_save(
            self.store, 'buyer@example.com', {'phone': 'MANUAL-PHONE'}, [], 0, 'review', 't1'))
        customer = self.store.customer('buyer@example.com')
        self.assertEqual(customer['fields']['phone'], 'MANUAL-PHONE')
        self.assertTrue(any(c['suggested'] == '+1 555 000 1111' for c in customer['conflicts']))

    def test_many_unidentified_clues_are_preserved_without_quadratic_identity_search(self):
        rows = [{'id': 'clue-' + str(n), 'product': 'Shell S1', 'sources': {}} for n in range(5000)]
        start = time.monotonic()
        value = normalize({'fields': {}, 'purchases': rows})
        self.assertLess(time.monotonic() - start, 5, 'Unidentified clues need no pairwise identity matching')
        self.assertEqual(len(value['product_clues']), 5000)
        self.assertEqual(value['purchases'], [])
        self.assertIsNone(value['purchase_count'])
