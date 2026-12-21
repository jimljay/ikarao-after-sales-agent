"""Local-only serial photo regressions. All mail, images and accounts are synthetic."""
import os
import subprocess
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

    def test_complete_photo_serial_ignores_score_but_not_conflicts_or_missing_suffix(self):
        for i,(text,confidence,ambiguous) in enumerate([
            ('SN: BKX012608010345',None,False),('SN: BKX012608010345',.46,False),
            ('SN: BKX01',.99,False),('SN: GDS22608010345',.99,True),
            ('SN: BKX012608010345\nSN: BKX012608019999',.99,True)]):
            tid='unclear'+str(i)
            file=self.fixture(tid)
            mail_sync.store().save_message_reading(tid,docs.ENGINE,{**file,'text':text,'status':'read',
                'confidence':confidence,'engine':'tesseract','image_engine':docs.IMAGE_ENGINE})
            value=self.profile(tid)
            if i < 2:
                self.assertEqual(value['profile']['product_summary']['serial_number'],'BKX012608010345')
                self.assertEqual(value['profile']['product_summary_sources']['serial_number']['method'],'attachment_format')
                self.assertTrue(any(c['field']=='serial_number' for c in value['candidates']))
            else:
                self.assertNotIn('serial_number',value['profile']['product_summary'],text)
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

    def test_about_rows_rescan_requires_exact_case_high_score_and_matching_label(self):
        import io
        from types import SimpleNamespace
        from app.sn_device import attachment_facts
        from app.workbench_features import extract_candidates
        data=io.BytesIO()
        Image.new('RGB',(900,300),'white').save(data,format='PNG')
        serial='GDS2a98765432109'
        def word(s,x,y,n,score=96):
            return f'5\t1\t{n}\t1\t1\t1\t{x}\t{y}\t260\t30\t{score}\t{s}\n'.encode()
        for name,y in [('Serial Number',90),('SN',90),('S/N',135),('序列号',90),('序列號',120)]:
            for value,score,ok in [(serial,91,True),(serial.upper(),95,False),(serial,76,False)]:
                with self.subTest(name=name,y=y,value=value,score=score):
                    raw=word(name,12,90,1)+word(serial,500,y,2,49)+word('MAC',12,190,3)
                    with patch.object(docs.subprocess,'run',return_value=SimpleNamespace(
                            returncode=0,stdout=word(value,1,2,1,score))) as call:
                        row=docs._tesseract_result(raw,data.getvalue(),'tesseract')
                    call.assert_called_once()
                    row.update(status='read',message_id='m',filename='screen.jpeg')
                    facts=list(attachment_facts({'thread_id':'t','attachment_readings':[row]},'m'))
                    self.assertEqual([a['value'] for a in facts],[serial] if ok else [])
                    self.assertEqual(row['confidence'],.49)
        for body in ['Serial Number:\nDevice Version 1234567','SN:\nFirmware Version 987654',
                     'S/N:\nMAC Address: 01:02:03:04:05:06','序列号：\nAA-BB-CC-DD-EE-FF',
                     'Serial Number:\nV2024.10.12','MAC: '+serial,'Device Version: '+serial]:
            self.assertFalse([a for a in extract_candidates({'turns':[{'body':body}]})
                              if a['field']=='serial_number'],body)

    def test_about_cached_v2_weak_read_repairs_once_and_wins_over_stale_draft_input(self):
        import base64,io
        from types import SimpleNamespace
        serial='BKX1f12345678901'
        file=self.fixture(text='Can I go back to the previous version on my Break X1?')
        buf=io.BytesIO()
        Image.new('RGB',(900,240),'white').save(buf,format='PNG')
        data=buf.getvalue()
        raw={'id':'t1','messages':[{'id':'m-t1','threadId':'t1','payload':{'parts':[
            {'filename':'label.png','mimeType':'image/png','body':{'data':base64.urlsafe_b64encode(data).decode()}}]}}]}
        archive=mail_sync.store()
        archive.save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[],raw)
        old={**file,'engine':'tesseract','image_engine':'image-sn-v2','confidence':.05,
             'sn_scores':{'0':.52},'status':'read','text':'Serial Number '+serial}
        archive.save_message_reading('t1',docs.ENGINE,old)
        archive.save_reading(data,'image-sn-v2',old)
        tokens=(b'5\t1\t1\t1\t1\t1\t5\t90\t150\t30\t96\tSerial Number\n'
                b'5\t1\t1\t1\t1\t2\t500\t91\t260\t30\t52\t'+serial.encode()+b'\n')
        with patch.object(docs.shutil,'which',return_value='tesseract'),patch.object(docs.subprocess,'run',
                side_effect=[SimpleNamespace(returncode=0,stdout=tokens),
                             SimpleNamespace(returncode=0,stdout=tokens.splitlines()[1].replace(b'\t52\t',b'\t94\t'))]) as call:
            first=self.profile()
            if first['inquiry'].get('sn_reading_pending'):first=self.profile()
            second=self.profile()
        self.assertEqual(call.call_count,2)
        self.assertEqual(first['profile']['product_summary']['serial_number'],serial)
        self.assertEqual(second['profile']['revision'],first['profile']['revision'])
        self.assertTrue(any(p.get('serial_number')==serial for p in second['profile']['purchases']))
        ctx=docs.available_for_draft(dict(self.data,attachments=[file],attachment_readings=[old]))
        self.assertEqual(ctx['attachment_readings'][0]['sn_scores'],{'0':.94})
        self.gmail.read_review_thread.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    @staticmethod
    def barcode_photo(token,angle):
        import zxingcpp as zx
        code=zx.create_barcode(token,zx.BarcodeFormat.Code128).to_image(scale=3)
        bars=Image.frombytes('L',(code.shape[1],code.shape[0]),bytes(code))
        page=Image.new('L',(880,560),255)
        page.paste(bars,(100,170))
        ImageDraw.Draw(page).text((140,334),'SN: '+token,fill=0,font=ImageFont.load_default(size=28))
        return page.rotate(angle,expand=True,fillcolor=20,resample=Image.Resampling.BICUBIC)

    def test_machine_barcode_must_match_printed_text_including_case_and_zeros(self):
        from app.sn_device import trusted_readings
        token='GDS02a123456789001'
        for angle in (0,72,-108,161):
            image=self.barcode_photo(token,angle)
            with patch.object(docs,'_printed_serial',return_value='SN: '+token):
                self.assertEqual(docs._barcode_label(image),token)
        for label in ('Order: '+token,token,'SN: '+token.upper(),'SN: '+token.replace('02','2'),''):
            with patch.object(docs,'_printed_serial',return_value=label):
                self.assertIsNone(docs._barcode_label(image))
        with patch.object(docs,'_printed_serial',return_value='SN: '+token):
            row=docs._with_barcode(image,dict(text='SN: BKX012345678910',confidence=.98,engine='tesseract'))
        self.assertTrue(row['barcode_conflict'])
        self.assertFalse(list(trusted_readings({'attachment_readings':[dict(row,status='read',message_id='m')]},'m')))

    def test_conflicting_print_cannot_fall_back_to_trusted_full_page_ocr(self):
        from app.sn_device import trusted_readings
        image=self.barcode_photo('GDS02a123456789001',72)
        printed='SN: GDS02a123456789002'
        with patch.object(docs,'_printed_serial',return_value=printed):
            row=docs._with_barcode(image,dict(text=printed,confidence=.99,engine='tesseract',
                                             kind='image',status='read',message_id='m',sn_scores={'0':.99}))
        self.assertTrue(row['barcode_conflict'])
        self.assertFalse(list(trusted_readings({'attachment_readings':[row]},'m')))

    def test_native_short_read_is_repaired_only_on_the_matching_label(self):
        token='GDS02a123456789001'
        short=token[:-2]
        image=self.barcode_photo(token,0)
        x,y=300/image.width,346/image.height
        def read(centre,word):
            with patch.object(docs,'_printed_serial',return_value='SN: '+token):
                return docs._with_barcode(image,dict(text='SN: '+word,engine='tesseract',
                    _serial_centres={word:[centre]},sn_scores={'0':.95}))
        row=read((x,y),short)
        self.assertEqual(row.get('verified_code128'),token)
        self.assertEqual(row.get('barcode_short_read'),short)
        self.assertTrue(read((x,.90),short)['barcode_conflict'])
        self.assertTrue(read((x,y),short.upper())['barcode_conflict'])

    def test_short_read_requires_one_printed_band_at_the_token_centre(self):
        token='GDS02a123456789001'
        short='GDS02a1234567890'
        image=self.barcode_photo(token,0)
        def read(page,x,y):
            with patch.object(docs,'_printed_serial',return_value='SN: '+token):
                return docs._with_barcode(page,dict(text=short,engine='tesseract',
                    _serial_centres={short:[(x/page.width,y/page.height)]},sn_scores={'0':.95}))

        rotated=image.rotate(90,expand=True)
        self.assertEqual(read(rotated,346,image.width-300)['barcode_short_read'],short)
        def orientations(y):
            yield image,300,y
            yield image.transpose(Image.Transpose.ROTATE_90),y,image.width-300
            yield image.transpose(Image.Transpose.ROTATE_180),image.width-300,image.height-y
            yield image.transpose(Image.Transpose.ROTATE_270),image.height-y,300
        for args in orientations(346):
            self.assertEqual(read(*args)['barcode_short_read'],short)
        # Still inside the barcode strip, but below the only printed line.
        self.assertTrue(read(image,300,377)['barcode_conflict'])
        for y in (342,363,377):
            for args in orientations(y):
                self.assertTrue(read(*args)['barcode_conflict'])
        ImageDraw.Draw(image).text((140,363),short,fill=0,font=ImageFont.load_default(size=22))
        for y in (346,377):
            for args in orientations(y):
                row=read(*args)
                self.assertTrue(row['barcode_conflict'])
                self.assertEqual(row['text'],short)
                self.assertNotIn('barcode_short_read',row)
        ImageDraw.Draw(image).rectangle((0,330,image.width,400),fill=255)
        for args in orientations(346):
            self.assertTrue(read(*args)['barcode_conflict'])

    def test_printed_serial_reads_each_band_for_conflicting_labels(self):
        from types import SimpleNamespace
        token='GDS02a123456789001'
        image=self.barcode_photo(token,0)
        other='GDS02a123456789002'
        ImageDraw.Draw(image).text((140,363),'SN: '+other,fill=0,font=ImageFont.load_default(size=22))
        outputs=[SimpleNamespace(returncode=0,stdout=('SN: '+value+'\n').encode()) for value in (token,other)]
        with patch.object(docs.shutil,'which',return_value='tesseract'), \
             patch.object(docs.subprocess,'run',side_effect=outputs) as ocr:
            row=docs._with_barcode(image,dict(text='SN: '+token,engine='tesseract'))
        self.assertEqual(ocr.call_count,2)
        self.assertTrue(row['barcode_conflict'])

    def test_tallest_fourth_band_prevents_barcode_verification(self):
        import io
        import zxingcpp as zx
        token='GDS02a123456789001'
        other='GDS02a123456789002'
        image=self.barcode_photo(token,0)
        code,=zx.read_barcodes(image,formats=zx.BarcodeFormat.Code128)
        box=docs._barcode_strip_box(image,code.position)
        strip=image.crop(box)
        draw=ImageDraw.Draw(strip)
        draw.rectangle((0,1,strip.width,strip.height),fill=255)
        # Give each synthetic line a distinct shade so OCR follows the actual crop.
        labels={20:'SN: '+token,40:'Model',60:'Date',80:'SN: '+other}
        for shade,top,height in [(20,4,10),(40,17,7),(60,27,7),(80,37,20)]:
            draw.rectangle((40,top,strip.width-40,top+height-1),fill=shade)
        image.paste(strip,box)
        self.assertEqual(len(docs._strip_text_bands(strip)),4)

        def recognize(args,*,input,**kwargs):
            with Image.open(io.BytesIO(input)) as line:
                shade=line.getpixel((line.width//2,line.height//2))
            return subprocess.CompletedProcess(args,0,stdout=labels[shade].encode())

        with patch.object(docs.shutil,'which',return_value='tesseract'), \
             patch.object(docs.subprocess,'run',side_effect=recognize):
            self.assertEqual(docs._printed_serial(strip).splitlines(),['SN: '+token,'Model','SN: '+other])
            self.assertIsNone(docs._barcode_label(image))
            row=docs._with_barcode(image,dict(text='SN: '+token,engine='tesseract'))
        self.assertTrue(row['barcode_conflict'])
        self.assertNotIn('verified_code128',row)

    def test_later_band_timeout_preserves_printed_serial_conflict(self):
        token='GDS02a123456789001'
        other='GDS02a123456789002'
        image=self.barcode_photo(token,0)
        ImageDraw.Draw(image).text((140,363),'SN: '+other,fill=0,font=ImageFont.load_default(size=22))
        first=subprocess.CompletedProcess(['tesseract'],0,stdout=('SN: '+other).encode())
        for error in (subprocess.TimeoutExpired('tesseract',5),OSError('OCR unavailable')):
            with self.subTest(error=type(error).__name__), \
                 patch.object(docs.shutil,'which',return_value='tesseract'), \
                 patch.object(docs.subprocess,'run',side_effect=[first,error,first,error]) as ocr:
                decoded=set()
                self.assertIsNone(docs._barcode_label(image,decoded=decoded))
                self.assertEqual(decoded,{token,other})
                row=docs._with_barcode(image,dict(text='SN: '+token,engine='tesseract'))
                self.assertEqual(ocr.call_count,4)
                self.assertTrue(row['barcode_conflict'])
                self.assertNotIn('verified_code128',row)

    def test_v3_empty_reading_to_rotated_barcode_profile_and_draft(self):
        import io
        import base64
        from app.sn_device import attachment_facts
        token='BKX019876543210002'
        file=self.fixture(text='My Break X1 shuts down. Here is the label.')
        buf=io.BytesIO()
        self.barcode_photo(token,108).convert('RGB').save(buf,format='MPO',save_all=True,
            append_images=[Image.new('RGB',(320,240),'gray')],quality=95)
        with Image.open(io.BytesIO(buf.getvalue())) as check:
            self.assertEqual((check.format,check.n_frames),('MPO',2))
        data=buf.getvalue()
        raw={'id':'t1','messages':[{'id':'m-t1','threadId':'t1','payload':{'parts':[
            {'filename':'label.png','mimeType':'image/png','body':{'data':base64.urlsafe_b64encode(data).decode()}}]}}]}
        archive=mail_sync.store()
        archive.save(self.data,{'reply_state':'pending','customer':'alex@example.com'},[],raw)
        old={**file,'engine':'tesseract','image_engine':'image-sn-v3','confidence':.61,
             'sn_scores':{},'status':'read','text':'LOGO'}
        archive.save_message_reading('t1',docs.ENGINE,old)
        archive.save_reading(data,'image-sn-v3',old)
        with patch.object(docs,'ocr_image',return_value=old),patch.object(docs,'_printed_serial',
                return_value='SN: '+token) as confirm:
            first=self.profile()
            if first['inquiry'].get('sn_reading_pending'):first=self.profile()
            second=self.profile()
        confirm.assert_called_once()
        self.assertEqual(first['profile']['product_summary']['serial_number'],token)
        self.assertEqual(second['profile']['revision'],first['profile']['revision'])
        self.assertTrue(any(p.get('serial_number')==token for p in second['profile']['purchases']))
        ctx=docs.available_for_draft(dict(self.data,attachments=[file],attachment_readings=[old]))
        self.assertEqual(ctx['attachment_readings'][0]['verified_code128'],token)
        self.assertEqual([c['value'] for c in attachment_facts(ctx,'m-t1')],[token])
        self.assertIn(token,ctx['attachment_text'])
        self.gmail.read_review_thread.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()
