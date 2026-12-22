import unittest
from unittest.mock import patch

from app import attachment_sn_verification, image_evidence, paddle_evidence as pe

A = 'BKS2b25031700842'
B = 'BKX01a24081500576'


def cell(text, x, y, width=85, height=12, slope=0, score=.98):
    corners = [[x, y], [x+width, y+slope*width], [x+width, y+height+slope*width], [x, y+height]]
    return [text, score], corners


def project(cells, layout=(), *, locked=False):
    rows, polygons = zip(*cells)
    result = {'text': {'rows': rows, 'polygons': polygons}, 'layout': layout}
    with patch.dict('os.environ', PADDLE_LOCAL_PAIR='1'), patch.object(pe, 'infer', return_value=result):
        row = pe.combine(b'test', {})
    row = image_evidence.local(row)
    file = {'filename': 'screen.jpeg', 'mime_type': 'image/jpeg'}
    row.update(**file, index=0, message_id='current')
    view = {'thread_id': 'ticket', 'attachment_readings': [row]}
    turn = {'id': 'current', 'body': 'Device screen attached.', 'attachments': [file]}
    result, _ = attachment_sn_verification.observation(
        view, {'latest_message_id': 'current'}, {'locked_fields': ['serial_number'] if locked else []}, [turn])
    return row, [result['value']] if result else []


class SpatialSerial(unittest.TestCase):
    def test_same_row_independent_of_order_and_slope(self):
        for label in ('Serial Number', 'S/N:', 'SN', '序列号'):
            for slope in (0, -.08, .07):
                # Right column sorted before its labels; another format-valid token belongs to Order.
                cells = [cell(B, 330, 102+300*slope, slope=slope),
                         cell(A, 330, 125+300*slope, slope=slope, score=.4),
                         cell('Order', 30, 102, slope=slope), cell(label, 30, 125, slope=slope)]
                with self.subTest(label=label,slope=slope):
                    self.assertEqual(project(cells)[1], [A])
                    self.assertEqual(project(cells[::-1])[1], [A])

    def test_empty_and_unrelated_cells(self):
        cells = [cell('Serial Number', 20, 90), cell(B, 330, 118),
                 cell('Order', 20, 118), cell('Model', 20, 60), cell('Shell S1', 330, 60)]
        self.assertEqual(project(cells, [('Serial Number\n'+B, None)])[1], [])
        for value in ('00:AA:22:BB:33:CC', 'V1.2.3', 'IKA12345', 'BKS2'):
            self.assertEqual(project(cells + [cell(value, 330, 90)])[1], [])

    def test_multi_device_conflict_and_sticker_compatibility(self):
        row, facts = project([cell('SN',20,40), cell('S/N',20,90), cell(A,240,40), cell(B,240,90)])
        self.assertTrue(row.get('serial_conflict'))
        self.assertFalse(facts)
        self.assertFalse(project([cell('SN',20,40),cell(A,200,40),cell(B,400,40)])[1])
        self.assertFalse(project([cell('SN',20,40),cell('SN',20,90),cell(A,240,40)])[1])
        self.assertEqual(project([cell(A,20,60),cell('SN',20,40)])[1], [A])

    def test_locked_serial_is_never_adopted(self):
        self.assertFalse(project([cell('SN',20,40), cell(A,200,40)], locked=True)[1])
