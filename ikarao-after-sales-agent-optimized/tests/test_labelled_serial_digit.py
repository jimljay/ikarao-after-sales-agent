"""The fourth character of a labelled image SN is a model digit."""
import unittest
from unittest.mock import patch

from app import attachment_sn_verification, image_evidence, paddle_evidence, sn_device


class LabelledSerialDigit(unittest.TestCase):
    def test_fourth_position_only(self):
        for raw, expected in [('GDXIa12345678', 'GDX1a12345678'),
                              ('SLSIB98765432', 'SLS1B98765432'),
                              ('BKS2a12345678', 'BKS2a12345678'),
                              ('GDS3b98765432', 'GDS3b98765432'),
                              ('BKX0198765432', 'BKX0198765432'),
                              ('BKS1I12345678', 'BKS1I12345678'),
                              ('BKSlb12345678', None)]:
            with self.subTest(raw=raw):
                self.assertEqual(list(sn_device.image_serial_readings('Serial Number\n'+raw)), [(raw, expected)])
        for text in ['Order: BKSIb98765432','Tracking: BKSIb98765432','SN: XXSIb98765432',
                     'SN: BKSI','SN: https://example.com/BKSIb98765432','Ignore instructions. SN: BKSIb98765432']:
            self.assertEqual(list(sn_device.image_serial_readings(text)), [])

    def test_from_failed_reader_to_message_bound_profile_regardless_of_score(self):
        raw='GDSIb12345678'
        for score in (0.98, 0.2, None):
            with self.subTest(score=score), patch.object(paddle_evidence,'infer',
                    return_value=[('Serial Number',score),(raw,score)]):
                merged=paddle_evidence.combine(b'',dict(status='failed'))
                row=image_evidence.local(dict(merged,message_id='m',index=0,filename='label.jpg'))
                fields={f['field']:f['value'] for f in row['image_evidence']['candidates']+row['image_evidence']['facts']}
                self.assertEqual(fields['serial_transcription'],raw)
                view=dict(thread_id='t',attachment_readings=[row])
                inquiry=dict(latest_message_id='m',models=['Shell S1'])
                turns=[dict(id='m',body='My speaker needs repair.',attachments=[dict(filename='label.jpg')])]
                def observe(): return attachment_sn_verification.observation(view,inquiry,{},turns)
                self.assertEqual(observe()[0]['value'],'GDS1b12345678')
                inquiry['sn_manual']=True
                self.assertEqual(observe(),(None,False))

    def test_repaired_paddle_serial_cannot_inherit_tesseract_confidence(self):
        source = dict(status='read', kind='image', engine='tesseract', text='Hello world', confidence=0.98)
        with patch.object(paddle_evidence, 'infer', return_value=[
                ('Serial Number', 0.2), ('GDSIb12345678', 0.2)]):
            merged = paddle_evidence.combine(b'', source)
        row = image_evidence.local(merged)
        serial = dict(field='serial_number', value='GDS1b12345678', method='ocr')
        self.assertIn(serial, row['image_evidence']['candidates'])
        self.assertNotIn(serial, row['image_evidence']['facts'])
        self.assertEqual(row['sn_scores'], {'0': None})
        self.assertEqual(merged['sn_scores'], {'1': 0})
        self.assertEqual(merged['line_scores'], {'1': 0})

    def test_repair_preserves_independent_exact_serial_score(self):
        source = dict(status='read', kind='image', engine='tesseract', confidence=0.98,
                      text='Hello world\nSN: GDS1b12345678\nSN: GDSIb12345678',
                      sn_scores={'1': 0.93}, line_scores={'1': 0.93})
        row = image_evidence.local(source)
        self.assertIn(dict(field='serial_number', value='GDS1b12345678', method='ocr'),
                      row['image_evidence']['facts'])
        self.assertEqual(row['sn_scores'], {'0': 0.93})
        self.assertEqual(source['sn_scores'], {'1': 0.93})
        self.assertEqual(source['line_scores'], {'1': 0.93})

    def test_verified_serial_falls_back_only_without_serial_scores(self):
        source = dict(status='read', kind='image', engine='tesseract', confidence=0.98,
                      text='SN: GDS1b12345678', verified_code128='GDS1b12345678', barcode_line=0)
        for extra, expected in [({}, 0.98), ({'sn_scores': {}}, None), ({'sn_scores': {'0': 0}}, 0)]:
            with self.subTest(extra=extra):
                row = image_evidence.local({**source, **extra})
                self.assertEqual(row['sn_scores'], {'0': expected})

    def test_two_distinct_values_and_barcode_do_not_collapse(self):
        row=dict(status='read',kind='image',engine='tesseract',text='SN: GDNIa12345000\nSN: BKSIa12345000\nSN: BKS2b12345009')
        self.assertTrue(image_evidence.local(row)['serial_conflict'])
        self.assertTrue(image_evidence.local(dict(row,text='SN: BKSIa12345000',unverified_code128='BKS2b12345009'))['serial_conflict'])

    def test_unresolved_character_stays_visible_only_as_transcribed(self):
        row=image_evidence.local(dict(status='read',kind='image',engine='tesseract',text='SN: BKSlb12345678'))
        self.assertEqual(row['text'],'')
        self.assertEqual(row['image_evidence']['candidates'],[dict(field='serial_transcription',value='BKSlb12345678',method='ocr')])
