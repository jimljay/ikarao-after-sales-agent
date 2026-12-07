"""Synthetic archive, local mirror and fake providers. No Gmail or network."""
import asyncio
import json
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_api
from app import learning, main, mail_sync, review_routes
from app.agent_runner import AfterSalesAgentRunner, apply_safety_guardrails
from app.llm_providers import LLMGenerationResult
from app.support_plan import plan_reply, internal_leak

ROOT = '/review/learning'
BODY = 'Both microphones have no sound.'
REPLY = 'Please confirm whether both microphones show the same indicator.'
METRICS = dict(intent=True, accuracy=True, rounds=True, emotion=True, tone=True)


class GuardTests(unittest.TestCase):
    def test_markdown_notes_and_hidden_labels(self):
        for note in ('**Internal note:** unsafe', '> ### Agent note: private', 'Internal_summary: hidden',
                     '内部评分：E2', '- **内部备注**：人工', '### **Agent Note**', '【内部评分】',
                     'Internal score: 4','**Internal memo:** private','[Internal] reminder',
                     'Priority score: 4/5. Emotion score: E2', 'Agent\u200b note: hidden', '"internal_summary": "staff"'):
            with self.subTest(note=note):
                self.assertTrue(internal_leak('Thank you.\n'+note))
        self.assertFalse(internal_leak('Please note that the internal battery is charging.'))

    def test_one_microphone_is_not_success_and_prior_replacement_stays_open(self):
        prior = 'Both microphones have no sound. Please send me a replacement unit.'
        for body in ("One microphone works perfectly, the other is dead.",
                     "One works well, but the other doesn't.", "Only one mic works now.",
                     "One microphone works fine. The second one has no sound.",
                     "一支麦克风恢复正常，另一支没有声音。", "Only my right microphone works now.",
                     "The problem is fixed for one speaker, but my other one keeps cutting out.",
                     "问题解决了一半。", "The issue is partially resolved."):
            with self.subTest(body=body):
                plan = plan_reply([{'body': prior}, {'body':body}])
                self.assertNotEqual(plan['intent'], 'resolved')
                result = apply_safety_guardrails({'status_label':'AI-Draft-Ready','draft_reply':REPLY},
                                                 body, customer_history_text=prior)
                self.assertEqual(result['status_label'],'AI-Escalation')


class Center(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        test_api.TestAPI.setUp(self)
        self.addCleanup(test_api.TestAPI.tearDown,self)
        self.history = review_routes.archive()
        self.mirror = mail_sync.store()
        self.payload = dict(thread_id='t1', draft_id='d1', goal=1, outcome='resolved',
                            metrics=METRICS, critical_error=False, strategy_id='reuse_evidence')
        self.turns = [dict(id='in1',sender='Synthetic <test@example.test>',body='PRIVATE-MAIL',is_support=False),
                      dict(id='out1',sender=self.settings.support_email,is_support=True,body=REPLY)]
        self.snapshot()

    def snapshot(self):
        self.mirror.save(dict(thread_id='t1',turns=self.turns),{},[])

    def call(self, suffix, body=None, code=200):
        path = ROOT+suffix
        response = (self.client.get(path,headers=test_api.HEADERS) if body is None
                    else self.client.post(path,headers=test_api.HEADERS,json=body))
        self.assertEqual(response.status_code,code,response.text)
        return response.json()

    def ticket(self, text=REPLY):
        calls = []
        async def generate(**kw):
            calls.append(kw)
            content = {'draft_reply':text,'status_label':'AI-Draft-Ready'} if len(calls)==1 else {'accepted':True}
            return LLMGenerationResult(json.dumps(content),'fake','fake',[],[])
        runner = AfterSalesAgentRunner(self.settings,provider=SimpleNamespace(
            provider_name='fake', supports_images=False, generate_with_tools=generate))
        ctx = dict(thread_id='t1',turns=[{'role':'customer','body':BODY}])
        with patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})), \
             patch('app.product_knowledge.retrieve',return_value={
                 'status':'matched','models':[],'requires_version':False,'references':[
                     dict(id='fact',value='PRIVATE-SPEC',status='ready',version=2,revision=4)]}):
            result = asyncio.run(runner.process_ticket(ctx))
        return ctx,result,calls

    def sent(self):
        ctx,result,_ = self.ticket()
        self.assertFalse(result['processing_error'])
        self.history.save_generated(ctx,result,'d1')
        self.history.event('t1','d1','generated_preview',{'preview_body':'NEVER ADOPTED'})
        self.history.event('t1','d1','sent',dict(message_id='out1',body=REPLY+' Thank you!'))

    def approve(self,row,code=200):
        return self.call('/cases/'+row['id']+'/review',dict(action='approve',revision=row['revision']),code)

    def test_end_to_end_approved_strategy_and_avoidance_in_both_prompts(self):
        self.sent()
        row = self.call('/feedback',self.payload)
        self.assertEqual(row['rating'],'excellent')
        self.assertGreater(row['edit_ratio'],0)
        self.assertLess(row['edit_ratio'],.4)
        self.assertEqual(row['references'][0]['version'],2)
        self.assertEqual(row['model'],'fake')
        self.assertTrue(row['rules_version'])
        self.assertEqual(row['customer_turns'],1)
        self.assertEqual(row['followups'],0)
        self.assertEqual(len(self.ticket()[2]),1)
        approved = self.approve(row)
        self.approve(row,409)
        bad = self.call('/feedback',{**self.payload,'goal':2,'intent':'microphone','outcome':'unresolved','strategy_id':'cover_goals',
                                     'metrics':{**METRICS,'rounds':False}})
        self.assertEqual(bad['kind'],'avoid')
        self.approve(bad)
        _,result,calls = self.ticket()
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[1]['tools'],[])
        for call in calls:
            self.assertIn(row['guidance'],call['user_prompt'])
            self.assertIn(bad['guidance'],call['user_prompt'])
            self.assertNotIn('PRIVATE-MAIL',call['user_prompt'])
        self.assertEqual(len(result['reply_focus_review']['learning']['cases']),2)
        self.turns.extend([dict(id='in2',sender='test@example.test',body='PRIVATE-FOLLOWUP'),
                           dict(id='in3',sender='other@example.test',body='EXCLUDED')])
        self.snapshot()
        page = self.call('/cases?status=approved&limit=1')
        self.assertEqual(page['total'],2)
        self.assertEqual(page['records'][0]['followups'],1)
        with learning.LearningStore(self.settings).db() as db:
            stored = str(list(db.iterdump()))
        for secret in ('PRIVATE-MAIL','PRIVATE-SPEC','PRIVATE-FOLLOWUP','test@example.test',REPLY,'NEVER ADOPTED'):
            self.assertNotIn(secret,stored)
            self.assertNotIn(secret,str(page))
        self.call('/cases/'+row['id']+'/review',dict(action='revoke',revision=approved['revision']))
        self.assertNotIn(row['guidance'],self.ticket()[2][0]['user_prompt'])
        self.assertEqual(self.call('/summary')['revoked'],1)

    def test_no_unverified_sources_implicit_outcomes_or_staff_approval(self):
        self.assertEqual(self.client.get(ROOT+'/summary').status_code,401)
        self.call('/feedback',self.payload,404)
        self.sent()
        self.call('/feedback',{**self.payload,'body':'raw'},422)
        self.call('/feedback',{**self.payload,'critical_error':0},422)
        self.call('/feedback',{**self.payload,'strategy_id':'untrusted instructions'},422)
        for index,override in enumerate((dict(outcome='unknown'),dict(critical_error=True),
                                         dict(metrics={}),dict(outcome='partial')),1):
            row = self.call('/feedback',{**self.payload,**override,'goal':index})
            self.approve(row,422)
        self.assertEqual(self.call('/summary')['known'],3)
        self.assertEqual(self.call('/summary')['average'],1)
        self.assertEqual(self.call('/summary')['unknown'],1)
        staff = dict(id='s1',role='staff',username='account')
        with patch.object(review_routes.UserStore,'session',return_value=staff):
            self.assertFalse(self.call('/summary')['can_review'])
            path = ROOT+'/cases/'+row['id']+'/review'
            for origin in ('https://bad.example','http://testserver'):
                self.assertEqual(self.client.post(path,headers={'Origin':origin},json={
                    'action':'approve','revision':1}).status_code,403)
            self.assertEqual(self.client.post(ROOT+'/feedback',json=self.payload).status_code,403)
        self.call('/cases/'+row['id']+'/review',dict(action='reject',revision=1))
        self.assertEqual(self.call('/summary')['rejected'],1)
        with patch.object(main,'_settings',replace(self.settings,support_email='other@example.test')):
            self.assertEqual(self.call('/summary')['total'],0)
            self.call('/feedback',self.payload,404)
            self.approve(row,404)

    def test_approval_invalidated_on_edit_and_mid_lookup_revocation(self):
        self.sent()
        row = self.approve(self.call('/feedback',self.payload))
        self.call('/feedback',self.payload,409)
        from app.support_retrieval import retrieve_cases
        def withdraw(query, candidates, **kwargs):
            learning.LearningStore(self.settings).review(row['id'],'revoke',2,None,'admin')
            return retrieve_cases(query,candidates,**kwargs)
        with patch('app.support_retrieval.retrieve_cases',side_effect=withdraw):
            self.assertEqual(self.ticket()[1]['reply_focus_review']['learning']['cases'],[])
        updated = self.call('/feedback',{**self.payload,'revision':3})
        self.assertEqual(updated['status'],'pending')
        self.assertEqual(self.ticket()[1]['reply_focus_review']['learning']['cases'],[])
        self.approve(updated)
        edited = self.call('/feedback',{**self.payload,'revision':5,'outcome':'unknown'})
        self.assertIsNone(edited['score'])
        self.assertEqual(self.call('/summary')['approved'],0)

    def test_unavailable_retriever_and_internal_note(self):
        self.sent()
        self.approve(self.call('/feedback',self.payload))
        with patch('app.support_retrieval.retrieve_cases',side_effect=RuntimeError('offline')):
            _,result,calls = self.ticket()
            self.assertFalse(result['processing_error'])
            self.assertEqual(len(calls),1)
        for marker in ('**Internal note:** internal','Agent note: internal','Internal_summary: hidden','内部评分：4'):
            _,result,_ = self.ticket(REPLY+'\n'+marker)
            self.assertTrue(result['processing_error'],marker)
            self.assertEqual(result['draft_reply'],'')

    def test_offline_report_contains_no_targets_and_unknown_is_not_a_failure(self):
        from app.learning_blind import report
        from scripts.evaluate_support_outcomes import split_for
        self.sent()
        self.call('/feedback',{**self.payload,'outcome':'unknown'})
        store = learning.LearningStore(self.settings)
        with store.db() as db:
            row = json.loads(db.execute('SELECT data FROM cases').fetchone()[0])
        selected = split_for(row['group'])
        other = 'development' if selected == 'holdout' else 'holdout'
        self.assertEqual(report(store.path,self.settings.support_email,other)['status'],'no_data')
        result = report(store.path,self.settings.support_email,selected)
        self.assertIsNone(result['versions'][0]['resolved_rate_known_only'])
        self.assertEqual(result['versions'][0]['unknown'],1)
        self.assertNotIn(row['group'],str(result))
        self.assertNotIn('thread_id',str(result))
        self.assertEqual(report(store.path,'other@example.test',selected)['status'],'no_data')

    def test_adopted_rewrite_baseline_is_not_the_unrelated_original(self):
        ctx, result, _ = self.ticket()
        self.history.save_generated(ctx,result,'d1')
        preview = self.history.event('t1','d1','generated_preview',{
            **result,'preview_body':'Please check the indicator.','reply_focus_review':{'learning':{
                **result['reply_focus_review']['learning'], 'goals':['charging','microphone'],'model':'rewrite'}}})
        self.history.event('t1','d1','edited',{'reviewed_preview_id':preview,'after':'Please check both indicators.'})
        self.history.event('t1','d1','generated_preview',{'preview_body':'Unadopted revision'})
        self.history.event('t1','d1','sent',dict(message_id='out1',body='Please check both indicators.'))
        row = self.call('/feedback',{**self.payload,'goal':2})
        self.assertEqual(row['generation_id'],preview)
        self.assertEqual(row['model'],'rewrite')
        self.assertEqual(row['intent'],'microphone')
        self.assertGreater(row['edit_ratio'],0)
        self.assertLess(row['edit_ratio'],.4)

    def test_direct_send_wins_over_saved_and_later_unused_rewrites(self):
        ctx, result, _ = self.ticket()
        self.history.save_generated(ctx,result,'d1')
        def preview(model, body, tid='t1', did='d1'):
            return self.history.event(tid,did,'generated_preview',{
                'preview_body':body, 'reply_focus_review':{'learning':{
                    'intent':'microphone','model':model,'rules_version':'rules-'+model}}})
        saved = preview('saved','Earlier saved text')
        self.history.event('t1','d1','edited',{'reviewed_preview_id':saved})
        chosen = preview('direct',REPLY)
        unused = preview('unused','Unused draft')
        foreign = preview('foreign','Wrong draft',did='d2')
        other = preview('other','Wrong thread',tid='t2')
        for i, (ref, expected) in enumerate(((chosen,'direct'), (foreign,'saved'),
                                             (other,'saved'), (None,'saved')),1):
            with self.subTest(ref=ref):
                self.history.event('t1','d1','sent',dict(message_id='out1',body=REPLY,reviewed_preview_id=ref))
                row = self.call('/feedback',{**self.payload,'goal':i})
                self.assertEqual(row['model'],expected)
                self.assertEqual(row['rules_version'],'rules-'+expected)
                self.assertNotEqual(row['generation_id'],unused)
                self.assertEqual(row['generation_id'],chosen if expected=='direct' else saved)
                if expected == 'direct':
                    self.assertEqual(row['edit_ratio'],0)

    def test_bounded_ranking_requires_comparable_distinct_development_groups(self):
        self.call('/ranking',dict(action='publish',version=0),422)
        store = learning.LearningStore(self.settings)
        payload = {**self.payload,'intent':'microphone','revision':None}
        stats = dict(edit_ratio=0, model='fake',rules_version='r1',emotion='E1',priority=2,split='development')
        for i in range(20):
            row = store.feedback({**payload,'draft_id':f'd{i}','strategy_id':'cover_goals' if i<10 else 'reuse_evidence'},
                                 {**stats,'group':str(i),'edit_ratio':0 if i<10 else 1},'s')
            store.review(row['id'],'approve',1,None,'a')
        version = self.call('/ranking',dict(action='publish',version=0))
        self.assertEqual(version['ranking_version'],1)
        plan = dict(intent='microphone',priority=2,current_emotion='E1')
        with patch('app.support_retrieval.retrieve_cases',return_value=[]) as lookup:
            learning.retrieve(self.settings,plan,'r1')
            self.assertTrue(any(r.get('rank_adjustment') for r in lookup.call_args.args[1]))
            store.review(row['id'],'revoke',2,None,'admin')
            learning.retrieve(self.settings,plan,'r1')
            self.assertFalse(any(r.get('rank_adjustment') for r in lookup.call_args.args[1]))
        self.call('/ranking',dict(action='rollback',version=0,target=0),409)
        self.assertEqual(self.call('/ranking',dict(action='rollback',version=1,target=0))['ranking_version'],0)
        with store.db() as db:
            scores = json.loads(db.execute('SELECT data FROM rankings').fetchone()[0])
            rows = [json.loads(r[0]) for r in db.execute('SELECT data FROM cases')]
        self.assertTrue(all(abs(v)<=.05 for group in scores.values() for v in group.values()))
        for change in (dict(split='holdout'),dict(group='same'),dict(model='different')):
            self.assertFalse(learning.adjustments(rows[:10]+[{**r,**change} for r in rows[10:]]))
