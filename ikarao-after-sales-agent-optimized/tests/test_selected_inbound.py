"""A list selection binds disposition and manual generation to one customer message."""
import asyncio
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import test_api
import test_workbench
from app import mail_disposition, mailboxes, main, review_routes
from app.mail_sync import store
from app.workbench_users import digest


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


class ManualGenerate(unittest.TestCase):
    ready = test_api.TestAPI.ready
    tearDown = test_workbench.TestWorkbench.tearDown
    base = '/review/threads/thread'
    params = {'selected_message_id': 'c', 'confirmed': 'true'}
    origin = {'Origin': 'http://testserver'}
    password = 'synthetic-password-123'

    def setUp(self):
        test_workbench.TestWorkbench.setUp(self)
        self.thread = {
            'thread_id': 'thread',
            'turns': [turn('c', 'a@example.test', 'Which cable do I need?')],
            'subject': 'Test enquiry',
            'latest_rfc_id': '<customer@example.test>',
        }
        self.gmail.read_review_thread.return_value = self.thread
        self.gmail.find_workbench_draft = Mock(return_value=None)
        worker = patch.object(review_routes, 'start_selected_job')
        self.start_job = worker.start()
        self.addCleanup(worker.stop)

    def create_accounts(self):
        users = review_routes.users()
        users.setup(users.grant_setup(), 'test.admin', 'Admin', self.password)
        admin = users.users()[0]
        users.add(admin, 'test.staff', 'Staff', self.password, 'staff')
        return next(user for user in users.users() if user['username'] == 'test.staff')

    def login(self, client, username='test.staff'):
        response = client.post('/review/connect', headers=self.origin, json={
            'username': username, 'password': self.password,
        })
        self.assertEqual(response.status_code, 200, response.text)

    def generate(self):
        return self.client.post(self.base + '/generate', params=self.params, headers=self.origin)

    def assert_no_job(self):
        self.assertEqual(self.ops.jobs(), [])
        self.start_job.assert_not_called()
        self.runner.process_ticket.assert_not_called()

    def test_operator_cannot_generate_even_without_configured_accounts(self):
        response = self.client.post(self.base + '/generate', params=self.params, headers=test_api.HEADERS)
        self.assertEqual(response.status_code, 403, response.text)
        self.gmail.read_review_thread.assert_not_called()
        self.assert_no_job()

    def test_manual_generate_disabled_rejects_session(self):
        self.create_accounts()
        self.login(self.client)
        with patch.object(main, '_settings', replace(main.base_settings(), manual_generate_enabled=False)):
            response = self.generate()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['code'], 'manual_generate_disabled')
        self.gmail.read_review_thread.assert_not_called()
        self.assert_no_job()

    def test_confirmation_and_selected_message_are_required(self):
        self.create_accounts()
        self.login(self.client)
        for params in ({**self.params, 'confirmed': 'false'}, {'confirmed': 'true'}):
            with self.subTest(params=params):
                response = self.client.post(self.base + '/generate', params=params, headers=self.origin)
                self.assertEqual(response.status_code, 422, response.text)
        self.gmail.read_review_thread.assert_not_called()
        self.assert_no_job()

    def test_queues_selected_message_for_requesting_session_and_hides_job_from_other_user(self):
        staff = self.create_accounts()
        self.login(self.client)
        response = self.generate()
        self.assertEqual(response.status_code, 200, response.text)
        job_id = response.json()['job_id']
        status_url = response.json()['status_url']
        self.assertEqual(status_url, f'/review/jobs/{job_id}')
        job = self.ops.get('job:' + job_id)
        self.assertEqual(job['type'], 'workbench_prepare')
        self.assertEqual(job['payload']['thread_id'], 'thread')
        self.assertEqual(job['payload']['message_id'], 'c')
        self.assertEqual(job['payload']['requester'], staff['id'])
        self.assertEqual(job['payload']['requester_session'], digest(self.client.cookies[review_routes.COOKIE]))
        self.start_job.assert_called_once_with(job_id)

        own_status = self.client.get(status_url)
        self.assertEqual(own_status.status_code, 200, own_status.text)
        self.assertEqual(own_status.json()['status'], 'queued')
        self.assertNotIn('payload', own_status.json())
        other = TestClient(main.app)
        self.addCleanup(other.close)
        self.login(other, 'test.admin')
        self.assertEqual(other.get(status_url).status_code, 404)

    def test_worker_rejects_revoked_requesting_session(self):
        self.create_accounts()
        self.login(self.client)
        response = self.generate()
        self.assertEqual(response.status_code, 200, response.text)
        job = self.ops.get('job:' + response.json()['job_id'])
        review_routes.users().logout(self.client.cookies[review_routes.COOKIE])

        binding = mailboxes.current.set(mailboxes.bind(mailboxes.legacy()))
        try:
            with self.assertRaises(HTTPException) as refused:
                asyncio.run(main.execute_job(job))
            self.assertEqual(refused.exception.status_code, 403)
        finally:
            mailboxes.current.reset(binding)
        self.runner.process_ticket.assert_not_called()

    def test_manual_generate_queues_live_message_ahead_of_mirror(self):
        self.create_accounts()
        self.login(self.client)
        mirror = store()
        mirror.save(self.thread, {'latest_customer_message_id': 'c', 'reply_state': 'pending'}, [])
        self.gmail.read_review_thread.return_value = {
            **self.thread,
            'turns': [*self.thread['turns'], turn('c2', 'a@example.test', 'Here is my new question.')],
            'latest_rfc_id': '<new-customer@example.test>',
        }

        response = self.client.post(self.base + '/generate',
                                    params={**self.params, 'selected_message_id': 'c2'}, headers=self.origin)

        self.assertEqual(response.status_code, 200, response.text)
        job_id = response.json()['job_id']
        self.assertEqual(self.ops.get('job:' + job_id)['payload']['message_id'], 'c2')
        self.assertEqual(mirror.get('thread', include_state=True)['latest_customer_message_id'], 'c')
        self.start_job.assert_called_once_with(job_id)

    def test_existing_draft_is_ready_even_without_worker_or_model(self):
        self.create_accounts()
        self.login(self.client)
        self.gmail.find_workbench_draft.return_value = {
            **test_workbench.view(), **self.thread, 'parent_rfc_id': self.thread['latest_rfc_id'],
        }
        with patch.object(main, '_settings', replace(main.base_settings(), worker_enabled=False, llm_api_key='')):
            response = self.generate()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'ready')
        self.assertEqual(response.json()['draft']['id'], 'r1')
        self.assert_no_job()

    def test_no_reply_disposition_returns_conflict_without_looking_up_draft(self):
        self.create_accounts()
        self.login(self.client)
        store().save(self.thread, {'latest_customer_message_id': 'c', 'reply_state': 'pending'}, [])
        marked = self.client.put(self.base + '/messages/c/disposition', headers=self.origin,
                                 json={'action': 'no_reply', 'revision': 0})
        self.assertEqual(marked.status_code, 200, marked.text)
        response = self.generate()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.headers['x-reply-state'], 'no_reply')
        self.gmail.find_workbench_draft.assert_not_called()
        self.assert_no_job()
