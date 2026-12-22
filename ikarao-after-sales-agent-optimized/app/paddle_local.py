"""Offline helper. Invoked with an isolated Python installation and pre-staged weights only."""
import json
import sys
from pathlib import Path


def run(pixels, root, branch):
    from paddleocr import PaddleOCR, PPStructureV3
    det, rec, layout = 'PP-OCRv5_mobile_det', 'PP-OCRv5_mobile_rec', 'PP-DocLayout-S'
    names = [det, rec] if branch == 'text' else [det, rec, layout]
    if not all((root / n / 'inference.pdiparams').is_file() for n in names):
        raise FileNotFoundError('local model missing')
    common = dict(device='cpu', cpu_threads=1, enable_mkldnn=False,
                  text_det_limit_side_len=960, text_det_limit_type='max',
                  use_doc_orientation_classify=False, use_doc_unwarping=False,
                  use_textline_orientation=False, text_detection_model_name=det,
                  text_detection_model_dir=str(root / det), text_recognition_model_name=rec,
                  text_recognition_model_dir=str(root / rec))
    if branch == 'text':
        item = next(iter(PaddleOCR(**common).predict(pixels)))
        rows = [[line, float(score)] for line, score in zip(item['rec_texts'], item['rec_scores'])][:500]
        polygons = item.get('rec_polys')
        if polygons is None or len(polygons) < len(rows):
            return rows
        return {'rows': rows, 'polygons': [poly.tolist() if hasattr(poly, 'tolist') else poly
                                          for poly in polygons[:len(rows)]]}
    parser = PPStructureV3(**common, layout_detection_model_name=layout,
                           layout_detection_model_dir=str(root / layout),
                           use_table_recognition=False, use_formula_recognition=False,
                           use_seal_recognition=False, use_chart_recognition=False,
                           use_region_detection=False)
    item = next(iter(parser.predict(pixels)))
    return [[block['block_content'], None] for block in item.json['res']['parsing_res_list'][:500]]


if __name__ == '__main__':
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
    import io
    # Decode only the primary display frame (MPO auxiliary frames are not evidence).
    with Image.open(io.BytesIO(sys.stdin.buffer.read(20 * 1024 * 1024 + 1))) as image:
        if image.width * image.height > 30_000_000:
            raise ValueError('image size')
        frame = ImageOps.exif_transpose(image).convert('RGB')
        frame.thumbnail((2200, 2200))
        pixels = cv2.cvtColor(np.asarray(frame), cv2.COLOR_RGB2BGR)
    if sys.argv[2] == 'pair':
        # Run both independent processors in one disposable, CPU-only process.
        # Checkpoint each pass so a failed layout pass cannot erase text evidence.
        result = {}
        for branch in ('text', 'layout'):
            try:
                result[branch] = run(pixels, Path(sys.argv[1]), branch)
            except Exception:
                continue
            Path('pending').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
            Path('pending').replace('result')
    else:
        rows = run(pixels, Path(sys.argv[1]), sys.argv[2])
        Path('result').write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
