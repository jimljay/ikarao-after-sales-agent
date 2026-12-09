"""A mirrored list selection must have one customer parent through disposition."""
import unittest
from unittest.mock import patch

import test_api
import test_workbench
from app import mail_disposition
from app.mail_sync import store


def turn(mid,sender,body):
    return {'id':mid,'sender':sender,'body':body,'subject':'Test enquiry','received_ms':1800000000000}


class SelectedInbound(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready
    base='/review/threads/thread'

    def seed(self,extra=None):
        archive=store()
        customer=turn('c','a@example.test','Which cable do I need?')
        notice=turn('tracking','reminders@mailsuite.com','Reminder')
        turns=[customer,notice]
        state,mid='pending','c'
        if extra=='customer':
            turns.extend([turn('c2','a@example.test','There is a new question.'),dict(notice,id='tracking2')])
            mid='c2'
        if extra=='support':
            turns.extend([dict(turn('s',archive.mailbox,'Here is your answer.'),is_support=True),dict(notice,id='tracking2')])
            state='replied'
        view={'thread_id':'thread','turns':turns,'subject':'Test enquiry','latest_rfc_id':'<reminder@example.test>'}
        archive.save(view,{'latest_customer_message_id':mid,'reply_state':state},[])
        return archive

    def original(self,mid='c'):
        return self.client.get(self.base,params={'message_id':mid},headers=test_api.HEADERS)

    def mark(self):
        return self.client.put(self.base+'/messages/c/disposition',json={'action':'no_reply','revision':0},headers=test_api.HEADERS)

    def test_legacy_mirror_without_eligibility_flag_uses_customer_selection(self):
        self.seed()
        data=self.original().json()
        self.assertEqual(data['selected_message']['display_body'],'Which cable do I need?')
        self.assertEqual(len(data['turns']),2)
        self.assertEqual(self.original('tracking').status_code,404)
        ready=self.client.post(self.base+'/prepare-reply',json={'confirmed':True,'message_id':'c'},headers=test_api.HEADERS).json()
        self.assertEqual(ready['reason'],'trailing_notification')
        self.assertIsNone(ready['job_id'])
        self.assertEqual(ready['thread']['turns'][-1]['id'],'c')
        self.assertFalse(ready['thread']['latest_rfc_id'])
        self.assertEqual(self.mark().json()['disposition']['message_id'],'c')
        self.runner.process_ticket.assert_not_called()

    def test_new_customer_between_validation_and_commit(self):
        archive=self.seed()
        write=mail_disposition.set_status
        def race(*args):
            self.seed('customer')
            return write(*args)
        with patch.object(mail_disposition,'set_status',side_effect=race):
            result=self.mark()
        self.assertEqual((result.status_code,result.headers['x-reply-state']),(409,'newer_customer_message'))
        data=self.original().json()
        self.assertEqual((data['latest_customer_message_id'],data['selected_message_id']),('c2','c'))
        self.assertEqual(archive.search('pending')['total'],1)
        self.assertFalse(mail_disposition.audit(archive,'thread'))

    def test_support_reply_before_reminder_is_replied(self):
        self.seed('support')
        self.assertEqual(self.original().json()['reply_state'],'replied')
        result=self.mark()
        self.assertEqual((result.status_code,result.headers['x-reply-state']),(409,'already_replied'))
        self.assertEqual(self.original('s').status_code,404)
        self.gmail.send_review_draft.assert_not_called()
