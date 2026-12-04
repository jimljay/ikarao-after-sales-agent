"""Message-scoped disposal and concurrent operator actions; isolated SQLite and fake Gmail."""
import unittest

import test_api
import test_workbench
from app.mail_archive import CUTOFF_MS
from app.mail_sync import store


class IndependentNoReply(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def inbound(self, mid, offset):
        self.data['turns'] = [{'id': mid, 'sender': 'alex@example.com', 'body': 'Microphone question',
                               'received_ms': CUTOFF_MS + offset, 'role': 'customer'}]
        view = {**self.data, 'latest_customer_message_id': mid}
        store().save(view, {'reply_state': 'pending', 'latest_customer_message_id': mid,
                           'sender': 'alex@example.com', 'customer': 'alex@example.com',
                           'subject': 'Microphone question'}, ['alex@example.com'])

    def decide(self, mid, action, revision):
        return self.client.put('/review/threads/t1/messages/'+mid+'/disposition',
                               headers=test_api.HEADERS, json={'action': action, 'revision': revision})

    def listing(self, state):
        response = self.client.get('/review/mailbox', params={'state': state}, headers=test_api.HEADERS)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_old_decision_and_late_mirror_snapshot_do_not_hide_new_customer_message(self):
        self.inbound('m1', 1)
        r = self.decide('m1', 'no_reply', 0)
        self.assertEqual(r.status_code, 200, r.text)
        revision = r.json()['disposition']['revision']
        self.inbound('m1', 1)
        self.assertEqual(self.listing('pending')['total'], 0)
        self.assertEqual(self.listing('no_reply')['total'], 1)
        self.inbound('m2', 2)
        self.assertEqual(self.listing('pending')['threads'][0]['latest_customer_message_id'], 'm2')
        self.assertEqual(self.listing('no_reply')['threads'][0]['latest_customer_message_id'], 'm1')
        self.assertEqual(self.decide('m1', 'undo', revision).status_code, 200)
        self.inbound('m1', 1)
        self.assertEqual(self.listing('pending')['threads'][0]['latest_customer_message_id'], 'm2')
        self.assertEqual(self.listing('no_reply')['total'], 0)
        self.gmail.send_review_draft.assert_not_called()

    def test_human_confirmation_created_before_no_reply_cannot_send_after_the_decision(self):
        self.inbound('m1', 1)
        approval = self.client.post('/review/drafts/r1/prepare-send', headers=test_api.HEADERS,
                                    json={'revision': self.data['revision'], 'thread_revision': self.data['thread_revision']})
        self.assertEqual(approval.status_code, 200, approval.text)
        self.assertEqual(self.decide('m1', 'no_reply', 0).status_code, 200)
        result = self.client.post('/review/drafts/r1/send', headers=test_api.HEADERS,
                                  json={'token': approval.json()['token'], 'confirmed': True})
        self.assertEqual(result.status_code, 409)
        self.gmail.send_review_draft.assert_not_called()
