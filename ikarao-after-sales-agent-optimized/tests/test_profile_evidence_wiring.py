"""Synthetic mail only. Exercise the API, re-open and draft preparation."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_api
import test_workbench
import test_independent_acceptance as acceptance
import test_order_contact_summary as fixture
from app import customer_profiles, profile_evidence
from app.workbench_features import FeatureStore


class ProfileEvidenceProjection(unittest.TestCase):
    def test_old_customer_view_and_profile_merge_agree(self):
        view={'thread_id':'thread','turns':[fixture.turn('1','请回电至 '+fixture.CALL)]}
        with tempfile.TemporaryDirectory() as tmp:
            store=FeatureStore(Path(tmp)/'records.db',fixture.BOX)
            customer_profiles.ingest(view,None,store)
            persisted=store.customer(fixture.BUYER)
            self.assertEqual(persisted['fields']['phone'],fixture.CALL)
            self.assertEqual(persisted['sources']['phone']['evidence_template'],1)
            customer_profiles.ingest(view,None,store)
            self.assertEqual(persisted['revision'],store.customer(fixture.BUYER)['revision'])

    def test_no_other_person_quote_cancelled_or_cleared_number(self):
        project=fixture.OrderContact().values
        for lead in ['收件人电话：','请勿回电至 ','> 请回电至 ','my order number: ']:
            self.assertNotIn('phone',project([fixture.turn('1',lead+fixture.SHIP)])[0])
        rows=[fixture.turn('x','请回电至 '+fixture.SHIP,sender='other@example.test'),fixture.turn('1','请回电至 '+fixture.CALL)]
        self.assertEqual(project(rows)[0]['phone'],fixture.CALL)
        self.assertNotIn('phone',project(rows,{'fields':{'phone':''},'sources':{'phone':{'method':'manual','thread_id':'thread'}}})[0])
        rows.append(fixture.turn('2','请回电至 '+fixture.SHIP))
        self.assertIn('phone',project(rows)[1])


class RealEntrypoints(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    prepare_context=acceptance.IndependentERPEndToEnd.prepare_context
    service=acceptance.IndependentERPEndToEnd.service
    agent_run=acceptance.IndependentERPEndToEnd.agent_run

    def test_selected_mail_and_agent_consume_packaged_template(self):
        context=self.prepare_context()
        context['turns'][0]['body'] += '\n请回电至 '+fixture.CALL
        with patch.object(profile_evidence.template,'extract',wraps=profile_evidence.template.extract) as observe:
            for _ in range(2):
                observe.reset_mock()
                r=self.client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS)
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.json()['profile']['product_summary']['phone'],fixture.CALL)
                self.assertTrue(observe.called)
            observe.reset_mock()
            prompt=self.agent_run(context,self.service())
            self.assertTrue(observe.called)
            data=prompt.split("- Saved customer profile (",1)[1].split("\n",1)[1]
            fields=json.JSONDecoder().raw_decode(data)[0]['fields']
            self.assertEqual(fields.get('phone'),fixture.CALL)
