"""Synthetic inbound ranking and saved-copy language checks. No mail, model or network."""
import unittest
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
from unittest.mock import patch
from app.mail_priority import fields, projection
from app.reply_quality import target_language, review_quality
from app.turn_priority import HOUR

TZ=timezone(timedelta(hours=-6))
START=int(datetime(2026,12,10,9,39,13,tzinfo=TZ).timestamp()*1000)
BOX='team@example.test'
QUESTION='Could you tell me which cable to buy?'
AD='We manufacture speakers. Our quotation is attached. How many units do you need with your logo? Please reply soonest.'


def msg(text,h=0,role='customer',**kw):
    stamp=START+int(h*HOUR)
    return dict(body=text,id=str(stamp),received_ms=stamp,subject='Speaker question',role=role,
                sender=BOX if role=='support' else 'buyer@example.test',
                date=format_datetime(datetime.fromtimestamp(stamp/1000,TZ)),**kw)


def snapshot(*turns,state='pending'):
    parent=next(t['id'] for t in reversed(turns) if t['role']=='customer')
    s={'reply_state':state,'latest_customer_message_id':parent}
    with patch('time.time',return_value=turns[-1]['received_ms']/1000):
        return {**s,**projection(dict(thread_id='thread',turns=turns),s,BOX)}


def at(s,h):
    return fields(s,s['latest_customer_message_id'],START+round(h*HOUR))


class PriorityEvidence(unittest.TestCase):
    def test_elapsed_time_without_reopening(self):
        s=snapshot(msg(QUESTION))
        self.assertEqual([at(s,h)['business_priority'] for h in (0,24,24.01,48,48.01,72,72.01,240)],[2,2,3,3,4,4,5,5])
        self.assertTrue(at(s,240)['priority_severe_overdue'])
        self.assertIn('严重超时',at(s,240)['priority_reason'])
        for state in ('replied','no_reply'):
            self.assertEqual(at(snapshot(msg(QUESTION),state=state),240)['business_priority'],2)

    def test_solicitation_and_service_are_distinct(self):
        for text in (AD,'Test message. Please ignore.','Shop now! Limited-time offer. Unsubscribe'):
            s=snapshot(msg(text))
            if text not in (AD,'Test message. Please ignore.'):
                self.assertGreater(at(s,0)['business_priority'],1)
                s['ad_decision']=dict(mid=s['latest_customer_message_id'],key=s['ad_input'],
                                      status='ready',kind='pure_promotion')
            self.assertEqual([at(s,h)['business_priority'] for h in (0,241)],[1,1])
            self.assertIsNone(at(s,241)['priority_wait_hours'])
        for text in ('I want to buy 100 speakers. Can you quote us a price with our logo?',
                     'Is this an authorized dealer?\n----- Forwarded message -----\n'+AD,
                     'My speaker has no sound. '+AD,'My package has not arrived. Can you help?'):
            s=snapshot(msg(text))
            self.assertGreater(at(s,1)['business_priority'],1)
            self.assertEqual(at(s,241)['business_priority'],5)
        self.assertEqual(snapshot(msg(AD),msg(QUESTION,90))['priority_waiting_ms'],START+90*HOUR)

    def test_receipt_draft_and_reminder_are_not_answers(self):
        for ack in (msg('Received.',4,'support'),msg('This is an automatic reply.',5,'support'),
                    msg('Here is some boilerplate.',5,'support',human_reply=False),msg('Not sent',35,'draft')):
            s=snapshot(msg(QUESTION),ack,msg('Still waiting for an update.',60))
            self.assertEqual(s['priority_waiting_ms'],START)
            self.assertEqual(at(s,73)['business_priority'],5)
        s=snapshot(msg(QUESTION),msg('You can use the supplied power adapter.',65,'support'),msg('What is the price?',70))
        self.assertEqual(s['priority_waiting_ms'],START+70*HOUR)
        self.assertEqual(at(s,73)['business_priority'],2)

    def test_two_deadlines_and_repeated_request(self):
        text='Tracking marked out for delivery on Tuesday, December 8. If my parcel has not been\ndelivered by Monday, December 14, please issue a refund. Please reply with an update within 48 hours.'
        s=snapshot(msg(text),msg('Please reply with an update within 48 hours.',2))
        self.assertEqual(s['priority_deadline_ms'],START+48*HOUR)
        initial=snapshot(msg(text))
        self.assertEqual(initial['priority_deadline_kind'],'reply')
        self.assertEqual(initial['priority_deadlines'][1][:3],('delivery',None,int(datetime(2026,12,15,tzinfo=TZ).timestamp()*1000)))
        self.assertEqual(at(initial,3)['business_priority'],4)
        self.assertEqual(at(initial,74)['business_priority'],5)
        self.assertEqual(at(snapshot(msg(text),msg('I called the carrier. Still waiting for an update.',8)),9)['priority_deadline_ms'],START+48*HOUR)
        self.assertIsNone(at(snapshot(msg(text),msg('Here is the carrier update.',9,'support'),msg('Any update?',11)),12)['priority_deadline_ms'])

    def test_no_deadline_from_quoted_or_template_text(self):
        for suffix in ('> Please reply within 48 hours.', 'Automatic reminder: you must reply within 48 hours.',
                       '--\nYou must reply within 48 hours.', 'On Wednesday somebody wrote:\nI need a reply within 48 hours.'):
            self.assertIsNone(snapshot(msg(QUESTION+'\n'+suffix))['priority_deadline_ms'])

    def test_remain_safe_and_manual(self):
        s=snapshot(msg('The speaker is sparking now. '+AD))
        self.assertEqual(at(s,0)['business_priority'],5)
        s['priority_override']={'message_id':s['latest_customer_message_id'],'priority':4,'reason':'核对记录'}
        self.assertEqual(at(s,241)['business_priority'],4)
        self.assertEqual(at(s,241)['priority_automatic'],5)


class ReplyEvidence(unittest.TestCase):
    def test_explicit_request_and_operator(self):
        message=msg('Please cancel my order. Please reply in Chinese.')
        self.assertEqual(target_language([message]),'zh')
        self.assertEqual(target_language([message],'en'),'en')
        self.assertEqual(target_language([msg('请用英文回复，我想核对订单。')]),'en')
        self.assertEqual(target_language([msg('Please cancel my order.\n> Please reply in Chinese.')]),'en')

    def test_template_and_drafts_are_not_original_prose(self):
        for tail in ('\n订单摘要\n以下为您的订单信息，请核对并妥善保留。'*3,
                     '\n发件人：售后\n发送时间：昨天\n请用中文回复。','\nOn Tuesday support wrote:\n> 请用中文回复。'):
            self.assertEqual(target_language([msg('请帮忙取消。'),msg('Cancel order'+tail,2),
                                               msg('请用中文回复。',3,'draft')]),'en')

    def test_changed_copy_is_warning_only(self):
        view=dict(turns=[msg('Please cancel the order before shipping.')],body='您好，我们会先核实订单状态，再向您说明下一步。')
        before=view.copy()
        check=review_quality(view)
        self.assertTrue(check['language_mismatch'])
        self.assertEqual((check['target_reply_language'],check['reply_language']),('en','zh'))
        self.assertTrue(check['quality_warnings'])
        self.assertFalse(review_quality(view,'zh')['language_mismatch'])
        self.assertEqual(view,before)
