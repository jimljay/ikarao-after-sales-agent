"""Synthetic workbench only. No network clients or real mailbox operations."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import test_api
import test_workbench
from app import case_sop, main
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.support_plan import case_procedure


class SelectedProcedure(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def setup_ticket(self, body, subject='Question', previous=None):
        self.calls = []
        self.responses = []
        ctx = self.gmail.contexts['t1']
        ctx['subject'] = subject
        ctx['turns'] = [*(previous or []), dict(id='m-t1',role='customer',sender='alex@example.com',body=body)]
        self.data.update(subject=subject, turns=ctx['turns'])
        async def generate(**kw):
            self.calls.append(kw)
            if kw['tools']:
                for name in ('query_order_by_id_or_email','query_logistics_tracking','query_after_sales_work_orders'):
                    self.responses.append(await kw['tool_executor'](name,{'order_id':'SYNTHETIC'}))
                answer = {'draft_reply':'Please let us know which update options appear on the screen.',
                          'status_label':'AI-Draft-Ready','internal_summary':'fixture'}
            else:
                answer = {'accepted':True}
            return LLMGenerationResult(json.dumps(answer),'fake','fake',[],[])
        self.provider = SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=generate)
        self.agent = AfterSalesAgentRunner(self.settings,provider=self.provider)
        for guard in (patch.object(main,'_agent_runner',self.agent),
                      patch('app.customer_erp.prepare',AsyncMock(side_effect=AssertionError('live ERP'))),
                      patch('app.customer_erp.current',AsyncMock(side_effect=AssertionError('ERP refresh'))),
                      patch.object(self.agent,'_execute_tool',AsyncMock(side_effect=AssertionError('unsafe lookup')))):
            guard.start()
            self.addCleanup(guard.stop)
        return ctx

    def rewrite(self):
        return self.client.post('/review/drafts/r1/rewrite',headers=test_api.HEADERS,
                                json={'revision':test_workbench.REV,'confirmed':True})

    def test_new_draft_and_rewrite_share_only_the_selected_procedure_with_review(self):
        text = 'How can I update my KaraFun app? SYNTHETIC_PRIVATE_TOKEN'
        self.setup_ticket(text)
        result = asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['action'],'draft_created')
        preview = self.rewrite()
        self.assertEqual(preview.status_code,200,preview.text)
        self.assertEqual(len(self.calls),4)
        expected = case_sop.select_sop(text,'Question')
        self.assertEqual(expected['ids'],['02.1'])
        for write, review in (self.calls[:2],self.calls[2:]):
            self.assertEqual([tool.name for tool in write['tools']],['search_after_sales_kb'])
            self.assertEqual(review['tools'],[])
            self.assertEqual(json.loads(review['user_prompt'])['focus']['case_sop'],expected)
            self.assertIn(json.dumps(expected,ensure_ascii=False),write['user_prompt'])
            self.assertNotIn('SYNTHETIC_PRIVATE_TOKEN',expected['guidance'])
            self.assertNotIn('首次申请赠送权益',write['user_prompt']+write['system_instruction'])
            self.assertNotIn('首次申请赠送权益',review['user_prompt'])
        self.assertTrue(all(x['status']=='blocked' for x in self.responses))
        self.assertEqual(preview.json()['reply_focus_review']['case_sop']['ids'],['02.1'])
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_only_recent_same_customer_context_can_supply_an_attachment_topic(self):
        turns = [dict(role='customer',sender='other@example.test',body='Where is my refund?'),
                 dict(role='customer',sender='buyer@example.test',body='I cannot update the KaraFun app.'),
                 dict(role='support',body='Please activate your membership.'),
                 dict(role='customer',sender='buyer@example.test',body='Here is the photo.')]
        self.assertEqual(case_procedure(turns,'Re: Help','help@example.test')['ids'],['02.1'])
        self.assertNotIn('08.4',case_procedure(turns[:1]+turns[2:],'Re: Help','help@example.test')['ids'])
        self.assertIn('02.1',case_procedure([dict(body='Sent from my iPhone')],
                                             'How to update the app?','help@example.test')['ids'])

    def test_advisory_only_no_disposition_or_draft_mutation(self):
        self.setup_ticket('Daily sales report','Daily sales report')
        result = asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['action'],'needs_manual')
        self.assertTrue(result['suggested_no_reply'])
        self.assertFalse(self.processed.is_processed('m-t1'))
        self.assertEqual(self.gmail.created,[])
        self.assertEqual(self.rewrite().status_code,409)
        self.assertEqual(self.calls,[])
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_manual_check_is_not_a_completed_action_and_no_live_tools(self):
        ctx = self.setup_ticket('Where is my refund?')
        result = asyncio.run(self.agent.process_ticket(ctx))
        self.assertEqual(result['case_sop']['disposition'],'manual')
        self.assertEqual(result['status_label'],'AI-Escalation')
        self.assertEqual(result['erp_status'],'manual_verification')
        self.assertNotIn('Call Lingxing ERP tools',self.calls[0]['user_prompt'])
        self.assertEqual(len(self.responses),3)
        self.assertTrue(all(x['status']=='blocked' for x in self.responses))
        self.agent._execute_tool.assert_not_awaited()

    def test_cached_device_requires_current_confirmed_link_and_excludes_staff_notes(self):
        from app.agent_runner import _cached_order_evidence
        cache = MagicMock()
        snapshot = {'status':'ready','expires_at':2**32,'orders':[
            {'match_status':status,'order_number':str(idx),'confirmation_reason':'private',
             'tracking_numbers':['unverified-tracking'],'order_status':'unverified-status'}
            for idx,status in enumerate(('confirmed','manual_confirmed','candidate','rejected'))]}
        cache.read.return_value = snapshot
        with (patch('app.customer_erp.store',return_value=cache),
              patch('app.customer_erp.inputs',return_value=('buyer@example.test','scope',[],set(),False)),
              patch('app.customer_erp.display_result',return_value=snapshot) as display):
            value = _cached_order_evidence({},self.settings)
            self.assertEqual(value['orders'],[{'order_number':'0'},{'order_number':'1'}])
            display.assert_called_once_with(cache,'buyer@example.test',[],set(),snapshot)
            snapshot['status'] = 'loading'
            self.assertEqual(_cached_order_evidence({},self.settings)['orders'],[])
            snapshot.update(status='ready',expires_at=1)
            self.assertEqual(_cached_order_evidence({},self.settings)['orders'],[])
            cache.claim.assert_not_called()

    def test_safety_outranks_notice_or_legacy_steps(self):
        ctx = self.setup_ticket('My charger caught fire.','Daily sales report')
        result = asyncio.run(self.agent.process_ticket(ctx))
        self.assertEqual(result['case_sop']['ids'],['09.1'])
        self.assertEqual(result['status_label'],'AI-Escalation')
        self.assertIn('emergency services',result['draft_reply'])
        self.assertNotIn('unplug',result['draft_reply'])
        self.assertNotIn('urgently reviewing',result['draft_reply'])

    def test_two_failed_mics_get_a_tool_free_second_check(self):
        ctx = self.setup_ticket('Both microphones show no charging light. The speaker is fully charged.')
        result = asyncio.run(self.agent.process_ticket(ctx))
        self.assertEqual(result['case_sop']['ids'], ['04.1'])
        self.assertEqual(result['reply_focus_review']['status'], 'accepted')
        self.assertEqual(self.calls[-1]['tools'], [])

    def test_blocked_refund_promise_keeps_a_specific_next_step(self):
        ctx = self.setup_ticket('Where is my refund? My return was delivered last week.')
        ctx['reply_language'] = 'en'
        async def promise(**kw):
            answer = dict(draft_reply='We will refund you today.', status_label='AI-Draft-Ready',
                          internal_summary='fixture')
            return LLMGenerationResult(json.dumps(answer), 'fake', 'fake', [], [])
        self.provider.generate_with_tools = promise
        result = asyncio.run(self.agent.process_ticket(ctx))
        self.assertTrue(result['human_decision_guarded'])
        self.assertEqual(result['status_label'], 'AI-Escalation')
        self.assertIn('check the refund record', result['draft_reply'])
        self.assertNotIn('today', result['draft_reply'])

    def test_fault_intake_is_one_request_not_a_diagnosis(self):
        ctx = self.setup_ticket("My Break X2 won't charge.")
        result = asyncio.run(self.agent.process_ticket(ctx))
        self.assertEqual(result['case_sop']['intake'], 'request_evidence')
        self.assertIn('ONE existing photo OR short video', self.calls[0]['system_instruction'])

    def test_one_submission_is_enough_for_manual_review(self):
        for msg, file, kind in [
                ('SN: DEMO678901', None, 'serial'),
                ('设备序列号：X123456', None, 'serial'),
                ('Please see attached.', 'unit.png', 'image'),
                ('Here it is.', 'clip.MOV', 'video'),
                ('Here is my clip https://drive.google.com/file/d/demo/view', None, 'media_link')]:
            with self.subTest(msg=msg):
                ctx = self.setup_ticket(msg, 'Re: Break X2 will not charge')
                ctx['attachments'] = [dict(message_id='m-t1', filename=file)] if file else []
                result = asyncio.run(self.agent.process_ticket(ctx))
                self.assertEqual(result['status_label'], 'AI-Escalation')
                self.assertEqual(result['case_sop']['received'], [kind])
                self.assertEqual(result['case_sop']['intake'], 'human_review')
                self.assertIn('勿重复索取', result['internal_summary'])
                self.assertNotIn('DEMO678901', str(result['case_sop']))

    def test_scope_and_safety_override_evidence_requests(self):
        from app.support_plan import evidence_intake
        def route(text, old=None, files=None):
            turns = [*(old or []),dict(id='new',role='customer',sender='a@example.com',body=text)]
            sop = case_procedure(turns,'',self.settings.support_email)
            return evidence_intake(dict(turns=turns,attachments=files or []),sop,self.settings.support_email)
        for text in ('My charger is smoking.', 'How do I pair my microphones?',
                     'I cannot find the firmware update option.', 'How long is battery life?'):
            self.assertIsNone(route(text))
        for role, sender in [('support','staff@example.com'),('customer','other@example.com'),
                             ('customer','a@example.com')]:
            prev = [dict(id='old',role=role,sender=sender,body='Here is my photo')]
            result = route("My speaker won't charge.",prev,[dict(message_id='old',filename='a.jpg')])
            self.assertEqual(result['received'], ['image'] if sender=='a@example.com' else [])
