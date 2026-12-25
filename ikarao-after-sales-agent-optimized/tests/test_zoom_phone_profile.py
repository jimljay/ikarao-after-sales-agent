"""Offline route regressions for the Zoom-only profile."""
import os
import time
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from app import company_device_lookup, review_routes, zoom_phone_media
from app import zoom_phone_fields as recognition
import test_zoom_phone


class PhoneProfile(unittest.TestCase):
    setUp=test_zoom_phone.ZoomPhoneEvents.setUp
    notification=test_zoom_phone.ZoomPhoneEvents.notification
    post=test_zoom_phone.ZoomPhoneEvents.post
    rows=test_zoom_phone.ZoomPhoneEvents.rows

    def allow_member_text(self, ids):
        from app import zoom_personal_media as pm, zoom_user_history as history
        target=('account','user','target')
        now=time.time()
        folder=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(pm,'GRANT',Path(folder)/'member'))
        pm.set_session(target,'fixture-member',pm.HISTORY+' '+pm.TEXT,now+600,now)
        rows=[dict(key='zoom_history_'+rid,recording_id=rid,call_id='call',call_element_id='leg-'+rid,
                   member_automatic=True, metadata_only=True, caller_number='',result='已接',date_time='fixture') for rid in ids]
        self.store._atomic(history.key(target),lambda _:(dict(rows=rows,synced_at=now),None))

    def test_late_transcript_and_manual_clear(self):
        self.allow_member_text(['recording'])
        self.client.headers['origin']='http://testserver'
        with patch.dict(os.environ,ZOOM_PHONE_REVIEWER_IDS='staff'), patch.object(review_routes,'users') as users, patch.object(zoom_phone_media,'get_media') as media, patch.object(company_device_lookup,'configuration',return_value=None):
            users.return_value.session.return_value={'id':'staff','role':'staff'}
            self.notification(caller_number='+12025550101',callee_number='+12025550102')
            key=next(r['key'] for r in self.rows() if r.get('kind')=='zoom_recording')
            path='/review/phone-sync/'+key+'/recognition/profile'
            r=self.client.get(path).json()
            self.assertEqual(r['status'],'pending')
            self.assertEqual(r['fields'],{'phone':'+12025550101'})
            self.notification('phone.recording_transcript_completed',caller_number='+12025550101',
                              transcript_download_url='https://zoom.us/recording_transcript/download/file')
            media.return_value={'text':'Caller: <Test+One@sub.example.org>\nAgent: staff@somewhere.example\nSN: BKS1a00000000123\nCall me at +1 202-555-0135.\nMy Amazon order #123-1234567-1234567.'}
            row=self.client.get(path).json()
            self.assertEqual(row['fields']['email'],'Test+One@sub.example.org')
            self.assertEqual(row['fields']['serial_number'],'BKS1a00000000123')
            self.assertEqual(row['fields']['product'],'Shell S1')
            self.assertEqual(row['fields']['order_number'],'123-1234567-1234567')
            self.assertEqual(row['fields']['channel'],'Amazon')
            self.assertEqual(recognition.number_key(row['fields']['callback_phone']),'2025550135')
            self.assertEqual(row['fields']['phone'],'+12025550101')
            self.assertEqual(self.client.get(path).json(),row)
            self.assertEqual(self.client.put(path,json={'fields':{'email':''},'revision':0}).status_code,200)
            self.assertNotIn('email',self.client.get(path).json()['fields'])
            self.assertEqual(self.client.put(path,json={'fields':{'email':'bad@example.org'},'revision':0}).status_code,409)
            self.assertTrue(media.called)
            self.assertTrue(all(call.kwargs['member_token']=='fixture-member' for call in media.call_args_list))
            self.notification(owner={'type':'user','id':'target','has_access_permission':False})
            self.assertEqual(self.client.get(path).status_code,404)

    def test_open_one_of_sixteen_imports_reads_only_its_transcript(self):
        self.allow_member_text(['history-'+str(i) for i in range(16)])
        from app import zoom_phone
        self.client.headers['origin']='http://testserver'
        with patch.dict(os.environ,ZOOM_PHONE_REVIEWER_IDS='staff'), patch.object(review_routes,'users') as users, patch.object(zoom_phone_media,'get_media') as media:
            users.return_value.session.return_value={'id':'staff','role':'staff'}
            for index in range(16):
                self.notification('phone.recording_transcript_completed',id='history-'+str(index),
                                  transcript_download_url='https://zoom.us/recording_transcript/download/synthetic-'+str(index))
            calls=zoom_phone.channel_status(users.return_value.session.return_value)['records']
            self.assertEqual(len(calls),16)
            path='/review/phone-sync/'+calls[-1]['key']
            media.return_value={'text':'Contact+Alias@example.org'}
            self.assertEqual(self.client.get(path+'/transcript').json()['text'],media.return_value['text'])
            self.assertEqual(self.client.get(path+'/recognition/profile').json()['fields']['email'],media.return_value['text'])
            self.assertEqual(self.client.get(path+'/recognition/profile').status_code,200)
            self.assertTrue(media.called)
            self.assertTrue(all(call.kwargs['member_token']=='fixture-member' for call in media.call_args_list))
            self.assertEqual({call.args[0]['transcript_file'] for call in media.call_args_list},
                             {self.store.get(calls[-1]['key'])['recording_id']})

    def test_spoken_digits_and_different_devices_stay_unconfirmed(self):
        raws=['SN: B K X one zero two','SN: BKS1a00001 two three','Order number: BKS1a00000123']
        for text in raws:
            self.assertNotIn('serial_number',recognition.summarize(recognition.extract(text,'zoom_transcript','m'),{})[0])
        rows=recognition.extract('My Break X2 has SN: BKS1a00000123','zoom_transcript','m')
        self.assertIn('serial_number',recognition.summarize(rows,{})[2])
        self.assertEqual(zoom_phone_media.transcript_text({'segments':[{'role':'agent','text':'a@external.example'},{'role':'caller','text':'me@example.com'}]},mark_staff=True),'Agent: a@external.example\nme@example.com')

    def test_activation_scoped_to_current_serial_and_cache(self):
        from app import zoom_phone_profile
        self.client.headers['origin']='http://testserver'
        cfg={'environment':'production','mailbox_ids':['fixture'],'url':company_device_lookup.PRODUCTION_URL}
        with patch.dict(os.environ,ZOOM_PHONE_REVIEWER_IDS='staff'), patch.object(review_routes,'users') as users, patch.object(company_device_lookup,'configuration',return_value=cfg), patch.object(zoom_phone_profile,'box_scope',return_value=['fixture',1]), patch.object(company_device_lookup,'fetch',return_value=company_device_lookup.result('found',first_activated_at='2021-01-01')) as fetch:
            users.return_value.session.return_value={'id':'staff','role':'staff'}
            self.notification()
            key=next(r['key'] for r in self.rows() if r.get('kind')=='zoom_recording')
            path='/review/phone-sync/'+key+'/recognition/profile'
            serial='BKS1a00000000123'
            r=self.client.put(path,json={'revision':0,'fields':{'serial_number':serial}})
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json()['activation']['first_activated_at'],'2021-01-01')
            self.assertEqual(self.client.get(path).json(),r.json())
            fetch.assert_called_once_with(cfg,serial)
            with patch.object(zoom_phone_profile,'box_scope',return_value=None):
                self.assertIsNone(self.client.get(path).json()['activation']['first_activated_at'])
            def clear_while_fetching(cfg,serial):
                zoom_phone_profile.apply_edit(self.store,'call-profile:'+key,
                    zoom_phone_profile.Edit(revision=2,fields={'serial_number':''}))
                return company_device_lookup.result('found',first_activated_at='2022-01-02')
            fetch.side_effect=clear_while_fetching
            updated=self.client.put(path,json={'revision':1,'fields':{'serial_number':'BKS1a00000000456'}}).json()
            self.assertNotIn('serial_number',updated['fields'])
            self.assertIsNone(updated['activation']['first_activated_at'])
            self.assertEqual(updated['sources']['serial_number']['method'],'manual')
