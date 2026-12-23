"""Synthetic barcodes, printed labels, and OCR segmentation responses."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_photo_serial as photo
from app import document_reading as docs


class ShortSerialLabel(unittest.TestCase):
    def reading(self, token, single_line, block, *, position=None, short=None):
        image=photo.SerialPhoto.barcode_photo(token,0)
        short=short or token[:-1]
        x,y=position or (300/image.width,346/image.height)
        modes=[]
        def tesseract(args, **kwargs):
            mode=args[-1]
            modes.append(mode)
            self.assertTrue(kwargs['input'].startswith(b'\x89PNG'))
            return SimpleNamespace(returncode=0,stdout=(single_line if mode=='7' else block).encode())
        with patch.object(docs.shutil,'which',return_value='tesseract'),patch.object(docs.subprocess,'run',side_effect=tesseract):
            row=docs._with_barcode(image,dict(text='SN: '+short,engine='tesseract',sn_scores={'0':.97},
                _serial_centres={short:[(x,y)]}))
        return row,modes

    def test_empty_line_recovers_only_from_exact_physical_label(self):
        for number in ('BKX2d00000000072','BKS1a00000000079','GDS2a00000000000'):
            with self.subTest(number=number):
                row,modes=self.reading(number,' \n','SN: '+number)
                self.assertEqual(modes,['7','6'])
                self.assertEqual(row['barcode_short_read'],number[:-1])
                self.assertEqual(row['verified_code128'],number)
                self.assertNotIn('barcode_conflict',row)

    def test_nonempty_disagreement_never_replaced_by_a_retry(self):
        number='BKX2d00000000072'
        for wrong in (number.upper(),number[:-1]+'8',number[:-1]):
            row,modes=self.reading(number,'SN: '+wrong,'SN: '+number)
            self.assertEqual(modes,['7'])
            self.assertTrue(row['barcode_conflict'])
            self.assertNotIn('verified_code128',row)

    def test_no_full_print_wrong_field_or_different_location_stays_conflicted(self):
        number='BKS1a00000000073'
        for block,position in [('',None),('Tracking number: '+number,None),
                               ('SN: '+number.upper(),None),('SN: '+number,(.5,.90))]:
            row,modes=self.reading(number,'',block,position=position)
            self.assertEqual(modes,['7','6'])
            self.assertTrue(row['barcode_conflict'])
            self.assertNotIn('verified_code128',row)
