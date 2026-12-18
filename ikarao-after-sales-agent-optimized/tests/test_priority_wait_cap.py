import os
import unittest
from unittest.mock import patch
from app.priority_evidence import HOUR, aging
from app.mail_priority import fields
from app.turn_priority import VERSION


class Waiting(unittest.TestCase):
    def rate(self, rank, hours, enabled):
        with patch.dict(os.environ, {"MAIL_PRIORITY_WAIT_CAP_4":"true" if enabled else "false"}):
            return aging(rank, "依据", "跟进", HOUR, (hours+1)*HOUR)

    def test_only_age_created_top_slot_changes(self):
        for hours in [0,24,25,48,49,72,73,239,240,1000]:
            for rank in [None,1,2,3,4,5]:
                with self.subTest(hours=hours,rank=rank):
                    old=self.rate(rank,hours,False)
                    new=self.rate(rank,hours,True)
                    self.assertEqual(new[0], 4 if old[0]==5 and rank in (2,3,4) else old[0])
                    self.assertEqual(new[2:],old[2:])

    def test_manual_danger_deadline_and_low_value(self):
        with patch.dict(os.environ, {"MAIL_PRIORITY_WAIT_CAP_4":"true"}):
            now=100*HOUR
            row=dict(priority_version=VERSION,priority_message_id="one",priority_code="routine",
                     priority_waiting_ms=HOUR,reply_state="pending",priority_safety="none")
            self.assertEqual(fields(row,"one",now)["business_priority"],4)
            for code in ("promotion","test_notice","closed"):
                item=dict(row,priority_code=code)
                if code=="promotion":
                    item.update(ad_input="hash",ad_decision=dict(mid="one",key="hash",kind="pure_promotion",status="ready"))
                self.assertEqual(fields(item,"one",now)["business_priority"],1)
            self.assertEqual(fields(dict(row,priority_code="danger"),"one",now)["business_priority"],5)
            self.assertEqual(fields(dict(row,priority_irreversible=True,priority_deadline_ms=now+1000),"one",now)["business_priority"],5)
            manual=dict(priority=2,message_id="one",reason="人工核实",revision="1")
            x=fields(dict(row,priority_override=manual),"one",now)
            self.assertEqual((x["business_priority"],x["priority_automatic"],x["priority_source"]),(2,4,"manual"))
            self.assertIsNone(fields(row,"two",now)["business_priority"])
