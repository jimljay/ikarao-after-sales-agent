"""Synthetic device encodings and context at the actual profile and OCR boundaries."""
import json
import unittest
from unittest.mock import patch

import httpx

import test_company_device_lookup as fixtures
from app import document_reading, image_evidence, mail_sync, paddle_evidence, sn_device
from app.workbench_features import extract_candidates


def fields(text, subject=''):
    view={'thread_id':'fixture','turns':[{'id':'m','body':text,'subject':subject}]}
    return [r['value'] for r in extract_candidates(view) if r['field']=='serial_number']


def paddle_serials(text):
    projected,_=paddle_evidence.identifiers([(line,None) for line in text.splitlines()])
    return [value for field,value in projected if field=='serial_number']


class Structure(unittest.TestCase):
    def test_each_evidenced_encoding_and_model(self):
        families={'Break X1':['BKX1b','BKX1aUSA'], 'Break X2':['BKX2a','BKX2b','BKX2d'],
                  'Shell S1':['BKS1a','GDS1a'], 'Shell S2':['BKS2a','BES2a','GDS2a'],
                  'Shell S3':['BKS3a','BKS3b']}
        for model,prefixes in families.items():
            for prefix in prefixes:
                number=prefix+'00000000071'
                with self.subTest(prefix=prefix):
                    self.assertEqual(fields(number),[number])
                    self.assertEqual(fields('See label',subject=number),[number])
                    self.assertEqual(paddle_serials(number),[number])
                    self.assertEqual(sn_device.hints(number,'m','body')[0]['model'],model)

    def test_older_numeric_x01_format_keeps_leading_zeros(self):
        serial='BKX01'+'0000000000071'
        self.assertEqual(fields(serial),[serial])
        self.assertEqual(paddle_serials(serial),[serial])
        self.assertEqual(fields(serial[:-1]),[])
        self.assertEqual(fields(serial+'1'),[])

    def test_languages_and_original_case(self):
        serial='beS2A00000000071'
        for text in (serial,'Numéro de série : '+serial,'Seriennummer='+serial,
                     '番号は'+serial+'です。','الرقم '+serial,'Номер изделия — '+serial):
            with self.subTest(text=text):
                self.assertEqual(fields(text),[serial])
                self.assertEqual(paddle_serials(text),[serial])

    def test_packaging_slash_label_is_not_a_product_or_logistics_code(self):
        serial='BKS2a00000002136'
        for line in ('SN/'+serial,'SN/ '+serial,'S/N / '+serial):
            with self.subTest(line=line):
                self.assertEqual([value for _,value in sn_device.image_serial_readings(line)],[serial])
                self.assertEqual(fields(line),[serial])
                self.assertEqual(paddle_serials(line),[serial])
        for line in ('MAC/'+serial,'UPC/'+serial,'FNSKU/'+serial,'EAN/'+serial,'https://example.test/SN/'+serial):
            with self.subTest(line=line):
                self.assertEqual(fields(line),[])
                self.assertEqual(paddle_serials(line),[])

    def test_checksum_and_independent_print_recover_bound_short_read_only(self):
        full='BKS2a00000002136'
        short=full[:-4]
        another='BKS2a00000002137'
        def decode(_image,decoded):
            decoded.add(full)
        for located,printed,expected in (
            (True, 'SN/'+full, [full]),
            (False, 'SN/'+full, []),
            (True, 'FNSKU/'+full, []),
            (True, 'SN/'+full+'\nSN/'+another, []),
            (True, 'SN/'+another, []),
        ):
            with (
                self.subTest(located=located,printed=printed),
                patch.object(document_reading,'_barcode_label',side_effect=decode),
                patch.object(document_reading,'_same_printed_line',return_value=located),
                patch.dict('os.environ',PADDLE_LOCAL_PAIR='1'),
                patch.object(paddle_evidence,'infer',return_value={
                    'text':[(line,.99) for line in printed.splitlines()], 'layout':[('Model: Shell S2',.95)]})
            ):
                result=document_reading._with_barcode(None,dict(text='SN/ '+short,kind='image',
                                                               status='read',engine='tesseract',confidence=0))
                self.assertTrue(result['barcode_conflict'])
                result=image_evidence.local(paddle_evidence.combine(b'synthetic',result))
                self.assertEqual([f['value'] for f in result['image_evidence']['facts'] if f['field']=='serial_number'],expected)
                self.assertEqual(bool(result.get('barcode_conflict')),not bool(expected))
                self.assertNotIn('_barcode_short_read_pending',result)

    def test_wrong_type_wrong_length_and_embedded_tokens(self):
        serial='BKS3b00000000098'
        for text in ('Order #: '+serial,'Tracking number:\n'+serial,'激活码：'+serial,
                     'Activation key: '+serial,'Shipment ID: '+serial,'Bestellnummer: '+serial,
                     'https://example.test/label/'+serial, 'x+'+serial+'@example.test',
                     serial+'.jpeg','SKU='+serial,serial[:-1],serial+'0',
                     'BKS3z00000000098','BKX1TEST000bad42','IKA7001','1Z1234567890123456'):
            with self.subTest(text=text):
                self.assertEqual(fields(text),[])
                self.assertEqual(paddle_serials(text),[])
                row=image_evidence.local(dict(kind='image',status='read',engine='tesseract',
                    text=text,confidence=.96,sn_scores={'1':.99}))
                self.assertFalse(any(v['field']=='serial_number' for group in ('facts','candidates')
                                     for v in row['image_evidence'][group]))

    def test_code_and_print_on_tracking_row_do_not_enter_profile(self):
        serial='BKS1a00000000078'
        polies=[[[200,10],[360,10],[360,35],[200,35]], [[0,10],[120,10],[120,35],[0,35]]]
        rows=[(serial,.99),('Tracking number',.99)]
        inference={'text':{'rows':rows,'polygons':polies},'layout':[(serial,.99)]}
        with patch.dict('os.environ',PADDLE_LOCAL_PAIR='1'),patch.object(paddle_evidence,'infer',return_value=inference):
            raw=paddle_evidence.combine(b'fixture',dict(text=serial,status='read',engine='tesseract',
                confidence=.99,unverified_code128=serial))
        projected=image_evidence.local(raw)
        self.assertNotIn('non_serial_values',projected)
        self.assertNotIn(serial,projected['text'])

    def test_unbound_truncated_number_still_conflicts_with_barcode(self):
        full='BKX2d00000000086'
        def decode(_image,decoded):
            decoded.add(full)
            return full
        with patch.object(document_reading,'_barcode_label',side_effect=decode):
            row=document_reading._with_barcode(None,{'text':full[:-1]})
        self.assertTrue(row.get('barcode_conflict'))
        self.assertNotIn('verified_code128',row)

    def test_labelled_legacy_positive_and_negative_on_separate_scored_lines(self):
        text='S/N:\nBKX01-TST123\nTracking number:\nBKS3b00000000098'
        row=image_evidence.local(dict(text=text,status='read',engine='tesseract',confidence=.6,
                                      sn_scores={'1':.95,'3':.99}))
        serials=[r['value'] for r in row['image_evidence']['facts'] if r['field']=='serial_number']
        self.assertEqual(serials,['BKX01-TST123'])


class ProfileLookup(unittest.TestCase):
    setUp=fixtures.DeviceLookup.setUp
    tearDown=fixtures.DeviceLookup.tearDown
    ready=fixtures.DeviceLookup.ready
    configure=fixtures.DeviceLookup.configure
    profile=fixtures.DeviceLookup.profile
    fixture=fixtures.DeviceLookup.fixture
    save=fixtures.DeviceLookup.save

    def test_bare_ocr_persists_exact_identifier_and_activation_once(self):
        serial='BES2a00000000071'
        stamp='2025-09-09 11:12:13'
        def upstream(request):
            self.assertEqual(json.loads(request.content)['sn'],serial)
            return httpx.Response(200,json=fixtures.page([{'sn':serial,'actAt':stamp}]))
        fetch=self.configure(upstream)
        attachment=self.fixture(text='The picture of my Shell S2 is attached.')
        row=image_evidence.local(dict(text=serial,status='read',engine='paddle-local',
                                      confidence=None,image_engine=document_reading.IMAGE_ENGINE))
        mail_sync.store().save_message_reading('t1',document_reading.ENGINE,dict(row,**attachment))
        first=self.profile()
        self.assertEqual(first['profile']['product_summary']['serial_number'],serial)
        self.assertEqual(first['activation']['first_activated_at'],stamp)
        self.assertEqual(self.profile()['activation'],first['activation'])
        fetch.assert_called_once()
        self.assertEqual(self.save(first,'').status_code,200)
        self.assertNotIn('serial_number',self.profile()['profile']['product_summary'])
        fetch.assert_called_once()
