"""Bounded offline text/layout passes. Only typed, corroborated clues enter the normal projection."""
import json
import math
from statistics import median
import os
from pathlib import Path
import re
import tempfile

from app import document_worker, sn_device


def enabled():
    return bool(os.getenv('PADDLE_LOCAL_PYTHON') and os.getenv('PADDLE_LOCAL_MODELS'))


def infer(data, branch):
    python = os.environ['PADDLE_LOCAL_PYTHON']
    models = os.environ['PADDLE_LOCAL_MODELS']
    if not Path(python).is_absolute() or not Path(models).is_absolute() or len(data)>20*1024**2:
        raise ValueError('local configuration or size')
    command = [python, '-I', '-B', str(Path(__file__).with_name('paddle_local.py')), models, branch]
    with document_worker.slot(), tempfile.TemporaryDirectory(prefix='paddle-local-') as work:
        env = dict(HOME=work, TMPDIR=work, PATH=os.defpath, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK='True',
                   OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1', HF_HUB_OFFLINE='1')
        path = Path(work)/'result'
        try:
            document_worker.run(command, data, 65 if branch == 'pair' else 45, env, work)
        except TimeoutError:
            if branch != 'pair' or not path.is_file():
                raise
        if path.stat().st_size > 512*1024:
            raise ValueError('output limit')
        return json.loads(path.read_text(encoding='utf-8'))


def identifiers(rows):
    from app.image_evidence import INSTRUCTION, PATTERNS, _kind, _private, _valid, receipt_channels
    lines = []
    scores = []
    blocked = False
    for value, score in rows:
        for line in value.splitlines():
            blocked |= _private(line)
            if INSTRUCTION.search(line):
                continue
            lines.append(sn_device.normalize_label(line.strip()))
            scores.append(score)
    body = '\n'.join(lines)
    output = {}
    # Flattening the rows keeps order/activation labels associated even when
    # their values came from the next text box. Scores are diagnostic only.
    for hit in sn_device.matches(body,complete=True):
        output[('serial_number',hit[0])] = scores[body.count('\n',0,hit.start())] or 0
    serial_line = (r'(?m:^[ \t]*(?:serial[ \t]*(?:number|no\.?)|s[ \t]*/?[ \t]*n|序列[号號])'
                   r'[ \t]*[:：#/]?[ \t]*(?:\n[ \t]*)?([A-Z0-9-]+)[ \t]*$)')
    for field, pattern in [('serial_number', serial_line),
                           *((k,PATTERNS[k]) for k in ('order_number','product','version','error_code','screen_text'))]:
        for hit in re.finditer(pattern, body, re.I):
            value = hit[1]
            if not _valid(field, value):
                continue
            start = body.count('\n', 0, hit.start())
            end = body.count('\n', 0, hit.end())
            grade = min((v or 0 for v in scores[start:end+1]), default=0)
            output[(field, value)] = grade
    if _kind(body)=='order':
        for hit in receipt_channels(body):
            grade = scores[body.count('\n',0,hit.start())]
            output[('channel',hit.group('platform') or hit.group('merchant'))] = grade or 0
    return output, blocked


_SERIAL_CELL = re.compile(r'(?:serial\s*(?:number|no\.?)|s\s*/?\s*n|序列[号號])\s*[:：#/]?', re.I)


def _cell(poly):
    # Paddle quadrilaterals run clockwise from the upper left.
    if len(poly) != 4 or any(len(point) != 2 for point in poly):
        return None
    (x0,y0), (x1,y1), (x2,y2), (x3,y3) = poly
    width = (x1+x2-x0-x3)/2
    height = (y2+y3-y0-y1)/2
    if width <= 0 or height <= 0 or not all(math.isfinite(n) for point in poly for n in point):
        return None
    return ((x0+x1+x2+x3)/4, (y0+y1+y2+y3)/4, width, height, (y1+y2-y0-y3)/(2*width))


def _paired_serial_rows(rows, polygons, *, label_pattern=_SERIAL_CELL):
    """Match a standalone SN label to its physical cell; None uses legacy text-only parsing."""
    if len(polygons) != len(rows):
        return None
    cells = [_cell(poly) for poly in polygons]
    if any(cell is None for cell in cells):
        return None
    # Estimate the page tilt from text baselines, not the order of detection.
    slopes = [cell[4] for cell in cells if cell[2] >= 2*cell[3]]
    slope = median(slopes) if slopes else 0
    paired = []
    labels = 0
    for i, (label, _) in enumerate(rows):
        if not label_pattern.fullmatch(label.strip()):
            continue
        labels += 1
        x, y, width, height, _ = cells[i]
        right = [(j, cell) for j, cell in enumerate(cells)
                 if cell[0]-cell[2]/2 > x+width/2]
        aligned = [j for j, (cx, cy, _, ch, _) in right
                   if abs((cy-y) - slope*(cx-x)) <= 0.55*min(height, ch)]
        if not aligned and not right:
            # A printed sticker may put the value directly below its label.
            aligned = [j for j, (cx, cy, cw, ch, _) in enumerate(cells)
                       if 0.65*height < cy-y <= 2.3*max(height, ch)
                       and abs((cx-cw/2)-(x-width/2)) <= height]
        # No choice by content if two cells share the row or an intervening label exists.
        if len(aligned) == 1:
            value, score = rows[aligned[0]]
            paired.append(('SN: ' + value.strip(), score))
    if label_pattern is _SERIAL_CELL and labels > 1 and (len(paired) != labels or any(
            not any(value for _, value in sn_device.image_serial_readings(sn_device.normalize_label(text)))
            for text, _ in paired)):
        # Several printed devices but not every serial cell could be bound.
        return []
    return paired if labels else None


def combine(data, reading):
    from app import image_evidence
    passes = {}
    original_tokens = []
    text_labelled = set()
    printed_models = {}
    catalog_label = re.compile(r'(?:model(?: name)?\s*[:：]\s*)?(' + image_evidence.MODEL + ')', re.I)
    statuses = {}
    blocked = False
    pair = None
    spatial = None
    excluded = set()
    if os.getenv('PADDLE_LOCAL_PAIR') == '1':
        try:
            pair = infer(data, 'pair')
            if not isinstance(pair, dict):
                pair = {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, TimeoutError):
            pair = {}
    for branch in ('text', 'layout'):
        try:
            rows = infer(data, branch) if pair is None else pair[branch]
            if branch == 'text' and isinstance(rows, dict):
                polygons = rows.get('polygons', [])
                rows = rows['rows']
                spatial = _paired_serial_rows(rows, polygons)
                # Detection order can put a value before its left-hand field label.
                other_cells = _paired_serial_rows(rows, polygons, label_pattern=sn_device._OTHER_ID)
                excluded.update(value for cell,_ in other_cells or []
                                if sn_device.BARE_SERIAL.fullmatch(value := cell.removeprefix('SN: ')))
            passes[branch], sensitive = identifiers(rows)
            serial_input = '\n'.join(text for text, _ in rows)
            if spatial is None:
                excluded.update(sn_device.other_identifiers(serial_input))
            else:
                # Cell coordinates outrank cross-line adjacency in either OCR dump.
                for line in serial_input.splitlines():
                    excluded.update(sn_device.other_identifiers(line))
            if spatial is not None:
                # Only override cross-line SN associations. Non-SN fields retain their own rules.
                passes[branch] = {k: v for k, v in passes[branch].items() if k[0] != 'serial_number'}
                inline = [(line, score) for value, score in rows for line in value.splitlines()]
                serial_input = ''
                for line, score in inline + (spatial if branch == 'text' else []):
                    for raw, value in sn_device.image_serial_readings(sn_device.normalize_label(line.strip())):
                        if value:
                            passes[branch][('serial_number', value)] = score or 0
                        if branch == 'text' and raw == value:
                            text_labelled.add(value)
                        if raw != value:
                            original_tokens.append(raw)
            if branch == 'text':
                if spatial is None:
                    text_labelled.update(value for raw,value in sn_device.image_serial_readings(
                        '\n'.join(sn_device.normalize_label(line.strip()) for line in serial_input.splitlines()))
                        if raw == value)
                previous_label = ''
                for label, grade in rows:
                    # A single catalog label printed on a package can stand on its own.
                    # Descriptions, compatibility captions and partial names do not qualify.
                    match = catalog_label.fullmatch(label.strip())
                    accessory_caption = re.search(r'(?:compatible with|accessor(?:y|ies) for|fits|适配|适用)\s*[:：]?$', previous_label, re.I)
                    previous_label = label.strip()
                    if match and not accessory_caption and image_evidence._score(grade):
                        name = match[1].casefold()
                        printed_models[name] = max(printed_models.get(name, 0), grade)
            original_tokens.extend(raw for raw, value in sn_device.image_serial_readings(
                serial_input) if raw != value)
            blocked |= sensitive
            statuses[branch] = 'read' if rows else 'empty'
        except (OSError, ValueError, KeyError, TypeError, AttributeError, TimeoutError):
            statuses[branch] = 'unavailable'
            passes[branch] = {}
    reading = {**reading, 'paddle_passes':statuses}
    text = reading.get('text', '')
    excluded.update(sn_device.other_identifiers(text))
    if excluded:
        # A corroborating barcode or a differently flattened OCR pass cannot turn
        # a known order/tracking field into the current device's serial.
        reading['non_serial_values'] = sorted(excluded)
    native = {m[0] for m in sn_device.matches(text, complete=True)} - excluded
    fields = set(passes['text']) | set(passes['layout'])
    repaired_barcode = None
    if pending := reading.pop('_barcode_short_read_pending', None):
        short, code = pending
        observed = native | {value for field,value in fields if field=='serial_number' and value not in excluded}
        if (code in text_labelled and code not in excluded and not reading.get('serial_conflict')
                and not observed-{short,code} and text.count(short)==1):
            # The checksum and the independent explicit print label agree. The
            # native shortened read was already bound to that barcode's same line.
            text = text.replace(short,code,1)
            native = {code}
            fields.discard(('serial_number',short))
            reading.pop('barcode_conflict',None)
            reading.update(barcode_short_read=short,unverified_code128=code)
            repaired_barcode = code
    sn_scores = dict(reading.get('sn_scores', {}))
    line_scores = dict(reading.get('line_scores', {}))
    barcode=reading.get('unverified_code128')
    serials = set(native)
    if barcode:serials.add(barcode)
    model_names = {value.casefold() for field, value in fields if field == 'product'}
    for field, value in sorted(fields):
        score = passes['text'].get((field,value), 0)
        agreed = (field,value) in passes['layout'] and .90 <= score <= 1
        if field == 'product' and len(model_names) == 1 and value.casefold() in printed_models:
            # Layout extraction can omit the short rotated text even when text OCR reads it.
            score = printed_models[value.casefold()]
            agreed = True
        if field == 'serial_number':
            if value in excluded:continue
            serials.add(value)
            if barcode==value and (value==repaired_barcode or .90<=score<=1) and not reading.get('barcode_conflict'):
                agreed=True
        elif field not in ('order_number', 'product') and not agreed:
            continue
        if not agreed and value in native:
            continue
        index = str(text.count('\n')+1 if text else 0)
        label='' if field in ('screen_text','version') else image_evidence.LABELS[field]+': '
        text += ('\n' if text else '') + label+value
        line_scores[index] = score if agreed else 0
        if field == 'serial_number':
            sn_scores[index] = line_scores[index]
            if agreed and barcode==value:
                reading.update(verified_code128=value,barcode_line=int(index))
                reading.pop('unverified_code128',None)
    if len(serials)>1:
        reading['serial_conflict'] = True
        reading.pop('verified_code128',None)
    for raw in list(dict.fromkeys(original_tokens))[:12]:
        idx = str(text.count('\n') + 1 if text else 0)
        text += ('\n' if text else '') + 'SN: ' + raw
        line_scores[idx] = 0
        sn_scores[idx] = 0
    if text and not reading.get('text'):
        reading.update(kind='image',engine='paddle-local',status='read',confidence=None)
        reading.pop('error', None)
    return {**reading,'text':text,'sn_scores':sn_scores,'line_scores':line_scores,
            'vision_blocked':blocked or reading.get('vision_blocked',False)}
