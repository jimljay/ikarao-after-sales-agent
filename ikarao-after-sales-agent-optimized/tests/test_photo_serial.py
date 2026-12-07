"""Local-only serial photo regressions. All mail, images and accounts are synthetic."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw, ImageFont
import test_api
import test_workbench
from app import document_reading as docs, mail_sync, feature_routes


def label(path, serial, angle):
    def font(size):
        try:return ImageFont.truetype('/System/Library/Fonts/Menlo.ttc' if Path('/System/Library/Fonts/Menlo.ttc').exists() else 'DejaVuSansMono.ttf',size)
        except OSError:return ImageFont.load_default(size=size)
    image=Image.new('RGB',(1320,340),'white')
    draw=ImageDraw.Draw(image)
    draw.text((80,35),'IKARAO    PRODUCT LABEL',font=font(43),fill='black')
    draw.text((80,145),'S/N: '+serial,font=font(78),fill='black')
    image.rotate(angle,expand=True,resample=Image.Resampling.BICUBIC,fillcolor='white').save(path)


class SerialPhoto(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown

    def profile(self, tid='t1'):
        response=self.client.get('/review/threads/'+tid+'/customer-profile',headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def fixture(self,tid='t1',text='Which charger works with my Ikarao Break X1?'):
        self.data.update(thread_id=tid)
        self.data['turns'][0].update(id='m-'+tid,body=text,attachments=[dict(filename='label.png',mime_type='image/png')])
        mail_sync.store().save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[])
        return dict(message_id='m-'+tid,filename='label.png',index=0,mime_type='image/png')

    @unittest.skipUnless(os.environ.get('RUN_NATIVE_SN_OCR')=='1','optional real local OCR engine')
    def test_real_png_to_profile(self):
        for i,(serial,angle,model) in enumerate([('BKX012608010345',0,'Break X1'),('BKX12608010345',-17,'Break X1'),
                                                 ('GDS22608010345',12,'Shell S2'),('BKX012608010345',20,'Break X1')]):
            with self.subTest(serial=serial,angle=angle):
                tid='photo'+str(i)
                file=self.fixture(tid,'Which charger works with my Ikarao '+model+'?')
                path=Path(self.tmp.name)/('label'+str(i)+'.png')
                label(path,serial,angle)
                original=path.read_bytes()
                result=docs.inspect_files(self.data,[{**file,'data':original}])
                row=result['attachment_readings'][0]
                print('synthetic PNG',angle,row.get('engine'),row.get('sn_scores'),flush=True)
                self.assertIn(serial,row['text'])
                profile=self.profile(tid)['profile']
                self.assertEqual(profile['product_summary']['serial_number'],serial)
                self.assertTrue(any(p.get('serial_number')==serial for p in profile['purchases']))
                self.assertEqual(profile['product_summary_sources']['serial_number']['message_id'],'m-'+tid)
                self.assertEqual(path.read_bytes(),original)
        self.gmail.read_review_thread.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_tesseract_word_confidence_old_cache_and_full_profile_persistence(self):
        import base64
        from types import SimpleNamespace
        file=self.fixture()
        path=Path(self.tmp.name)/'tilt.png'
        label(path,'BKX012608010345',16)
        data=path.read_bytes()
        raw={'id':'t1','messages':[{'id':'m-t1','threadId':'t1','payload':{'parts':[
            {'filename':'label.png','mimeType':'image/png','body':{'data':base64.urlsafe_b64encode(data).decode()}}]}}]}
        archive=mail_sync.store()
        archive.save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[],raw)
        legacy={**file,'text':'SN: BKX012608010345','engine':'tesseract','confidence':None,'status':'read'}
        archive.save_reading(data,docs.ENGINE,legacy)
        archive.save_message_reading('t1',docs.ENGINE,legacy)
        # Simulated real TSV layout. The brand word and the label marker are uncertain.
        tsv=(b'5\t1\t1\t1\t1\t1\t2\t3\t40\t20\t14.0\tLOGO\n'
             b'5\t1\t1\t1\t2\t1\t2\t4\t40\t20\t55.0\tS/N:\n'
             b'5\t1\t1\t1\t2\t2\t2\t5\t40\t20\t96.2\tBKX012608010345\n')
        with patch('app.document_reading.shutil.which',return_value='tesseract'), \
             patch('app.document_reading.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=tsv)) as call:
            result=self.profile()
            if result['inquiry'].get('sn_reading_pending'):
                self.assertEqual(result['inquiry']['resolution_status'],'pending')
                result=self.profile()
            again=self.profile()
        call.assert_called_once()
        self.assertIn('tsv',call.call_args.args[0])
        self.assertNotEqual(call.call_args.kwargs['input'],data)
        self.assertEqual(result['profile']['product_summary']['serial_number'],'BKX012608010345')
        self.assertEqual(result['profile']['revision'],again['profile']['revision'])
        self.assertEqual(result['inquiry']['revision'],again['inquiry']['revision'])
        source=again['profile']['product_summary_sources']['serial_number']
        self.assertEqual((source['thread_id'],source['message_id'],source['attachment']),('t1','m-t1','label.png'))
        self.assertEqual(source['reading_reliability'],'high_confidence_ocr')
        self.gmail.read_review_thread.assert_not_called()

    def test_review_only_uncertain_and_multiple_or_other_device_serials(self):
        for i,(text,confidence,ambiguous) in enumerate([
            ('SN: BKX012608010345',None,False),('SN: BKX012608010345',.46,False),
            ('SN: BKX01',.99,False),('SN: GDS22608010345',.99,True),
            ('SN: BKX012608010345\nSN: BKX012608019999',.99,True)]):
            tid='unclear'+str(i)
            file=self.fixture(tid)
            mail_sync.store().save_message_reading(tid,docs.ENGINE,{**file,'text':text,'status':'read',
                'confidence':confidence,'engine':'tesseract','image_engine':docs.IMAGE_ENGINE})
            value=self.profile(tid)
            self.assertNotIn('serial_number',value['profile']['product_summary'],text)
            if confidence is None or confidence<.85:
                self.assertEqual(value['profile']['product_summary_sources']['serial_number']['reading_reliability'],'needs_review')
                self.assertTrue(any(c['field']=='serial_number' for c in value['candidates']))
            if ambiguous:self.assertIn('serial_number',value['profile']['ambiguous_fields'])
        self.assertFalse(value['profile']['purchases'])

    def test_staff_model_alias_changing_device_and_clearing_serial(self):
        from app.customer_profiles import manual_save
        file=self.fixture()
        initial=self.profile()
        s=feature_routes.store()
        manual_save(s,initial['email'],{},[],initial['profile']['revision'],'staff','t1',
                    {'revision':initial['inquiry']['revision'],'models':['Ikarao Break X1']})
        mail_sync.store().save_message_reading('t1',docs.ENGINE,{**file,'text':'S/N: BKX01 2608 010345',
            'status':'read','engine':'tesseract','confidence':.97})
        current=self.profile()
        self.assertEqual(current['inquiry']['models'],['Ikarao Break X1'])
        self.assertFalse(current['inquiry']['sn_conflict'])
        self.assertEqual(current['profile']['product_summary']['serial_number'],'BKX012608010345')
        for serial in ('STAFF-CORRECTION-12',''):
            manual_save(s,current['email'],{'serial_number':serial},[{'id':p['id']} for p in current['profile']['purchases']],
                        current['profile']['revision'],'staff','t1',inquiry_revision=current['inquiry']['revision'])
            current=self.profile()
            self.assertEqual(current['profile']['product_summary'].get('serial_number',''),serial)
            self.assertFalse(current['inquiry']['sn_color'])
