"""Exercise the dated merchant statement and read-only handling of its legacy summary."""
import tempfile
import unittest
from pathlib import Path

from app.email_parser import should_skip_message, thread_notice
from app.mail_archive import MailArchive, CUTOFF_MS


class StatementReview(unittest.TestCase):
    def test_dated_statement_is_narrow_and_non_destructive(self):
        sender = 'Seel <merchant@seel.com>'
        subject = 'Your weekly billing statement from Seel (November 28, 2026 - December 4, 2026)'
        for address, title, skip in (
                (sender, subject, True), ('customer@example.test', subject, False),
                (sender, 'Fwd: ' + subject, False), (sender, subject + ' - Can you help?', False),
                ('merchant@seel.com.example.test', subject, False)):
            headers = {'from': address, 'subject': title}
            self.assertEqual(should_skip_message(headers, 'support@example.test')[0], skip)
            self.assertEqual(bool(thread_notice({'turns': [headers]})), skip)
        with tempfile.TemporaryDirectory() as td:
            store = MailArchive(Path(td) / 'qa.db', 'support@example.test')
            for tid, address in [('bill', sender), ('human', 'customer@example.test')]:
                store.save({'thread_id': tid, 'subject': subject,
                            'turns': [{'id': tid, 'sender': address, 'received_ms': CUTOFF_MS}]},
                           {'sender': address, 'customer': address, 'subject': subject,
                            'reply_state': 'pending', 'has_agent_draft': True}, [])
            with store.connection() as db:
                db.execute("UPDATE mail_threads SET summary=json_remove(summary,'$.latest_customer_ms')")
                before = list(map(tuple, db.execute('SELECT * FROM mail_threads ORDER BY id')))
            self.assertEqual([x['id'] for x in store.pending_page('', 'ready')['threads']], ['human'])
            self.assertEqual([x['id'] for x in store.search('notice')['threads']], ['bill'])
            self.assertEqual(store.search('all', scope='archive')['total'], 2)
            with store.connection() as db:
                self.assertEqual(before, list(map(tuple, db.execute('SELECT * FROM mail_threads ORDER BY id'))))
