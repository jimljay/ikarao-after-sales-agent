"""Read every supported attachment before drafting. Never execute document content."""
from __future__ import annotations
import asyncio
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import io
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
from time import time
import zipfile
from pathlib import Path
from app import document_worker as worker, paddle_evidence, sn_device
from xml.etree import ElementTree as ET

MAX_PAGES=80
MAX_CHARS=160000
MAX_IMAGE_PIXELS=30_000_000
ENGINE='document-ocr-v1'
IMAGE_ENGINE='image-observations-v9' + ('-dual-local-row5' if paddle_evidence.enabled() else '-label3')
IMAGE_UPGRADE_RETRY_SECONDS=300
_compile_lock=threading.Lock()

class DocumentError(ValueError):pass

class UnsupportedFormat(DocumentError):pass

def _bounded(text):
    if len(text)>MAX_CHARS:raise DocumentError('文件文字量超过完整处理限制，需人工核查；未截断后继续起草。')
    return text

def _open_image(data):
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    return Image.open(io.BytesIO(data))


def _check_image_size(image):
    if image.width * image.height > MAX_IMAGE_PIXELS:
        raise DocumentError('图片分辨率超出处理限制。')


def _image_frame_count(image, limit):
    # Auxiliary MPO images (e.g. phone HDR gain maps) are not evidence pages.
    if image.format == 'MPO':
        return 1
    if image.format in {'GIF', 'TIFF'}:
        # Pillow's n_frames walks the whole sequence for these formats.
        if not image.is_animated:
            return 1
        if limit > 1:
            for index in range(1, limit + 1):
                try:
                    image.seek(index)
                except EOFError:
                    image.seek(0)
                    return index
                _check_image_size(image)
    else:
        count = getattr(image, 'n_frames', 1)
        if count <= limit:
            return count
    raise DocumentError('图片帧数超过完整识别上限。')


def _image_rgb(image):
    from PIL import Image, ImageOps
    _check_image_size(image)
    image.load()
    try:
        image = ImageOps.exif_transpose(image)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError, struct.error):
        # The pixels are readable even when the orientation metadata is damaged.
        pass
    if image.has_transparency_data:
        rgba = image.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel('A'))
        return background
    return image.convert('RGB')


def _image_png(data):
    with _open_image(data) as image:
        out = io.BytesIO()
        _image_rgb(image).save(out, format='PNG')
        return out.getvalue()


def _thumbnail_local(data):
    with _open_image(data) as image:
        _image_frame_count(image, 1)
        thumbnail = _image_rgb(image)
        thumbnail.thumbnail((1600, 1600))
        out = io.BytesIO()
        thumbnail.save(out, format='JPEG', quality=90)
        return out.getvalue()

def _ocr_result(rows,engine):
    from app.sn_device import normalize_label, BARE_SERIAL
    text=[];scores={};line_scores={}
    for row in rows:
        line=normalize_label(row['text'])
        if BARE_SERIAL.search(line):
            scores[str(len(text))]=row.get('serial_confidence',row.get('confidence'))
        line_scores[str(len(text))]=row.get('confidence')
        text.append(line)
    return {'text':_bounded('\n'.join(text)),'engine':engine,'sn_scores':scores,'line_scores':line_scores,
            'confidence':min((r['confidence'] for r in rows if r.get('confidence') is not None),default=None)}


_SERIAL_LABEL = re.compile(
    r'(?:serial\s*(?:number|no\.?)|s\s*/?\s*n|序\s*列\s*[号號])\s*[:：#/]?\s*$', re.I)


def _confirm_serial(png, box, token, executable):
    """Rescan the value alone. A different spelling or case never confirms a label."""
    from PIL import Image, ImageOps
    x,y,w,h=box
    if h<8 or w<2*h or w*h>2_000_000:
        return None
    with Image.open(io.BytesIO(png)) as image:
        if min(x,y)<0 or x+w>image.width or y+h>image.height:
            return None
        pad=round(h*.4)
        area=image.crop((max(0,x-pad),max(0,y-pad),min(image.width,x+w+pad),min(image.height,y+h+pad)))
        crop=ImageOps.grayscale(area)
    if h>48:
        crop=crop.resize((round(crop.width*36/h),round(crop.height*36/h)),Image.Resampling.BICUBIC)
    out=io.BytesIO()
    crop.save(out,format='PNG')
    try:
        result=subprocess.run([executable,'stdin','stdout','-l','eng','--psm','7','tsv'],
                              input=out.getvalue(),capture_output=True,timeout=5)
        if result.returncode:return None
        words=[p for line in result.stdout.decode().splitlines()
               if len(p:=line.split('\t',11))==12 and p[0]=='5' and p[11].strip()]
        if len(words)==1 and words[0][11].strip()==token:
            score=float(words[0][10])/100
            if .85<=score<=1:return score
    except (OSError,subprocess.TimeoutExpired,ValueError):
        pass
    return None


def _tesseract_result(data, png=None, executable=None):
    """Use the serial word's score, never the page minimum or a neighbouring value."""
    from app.sn_device import BARE_SERIAL
    lines={}
    for line in data.decode('utf-8').splitlines():
        parts=line.split('\t',11)
        if len(parts)!=12 or parts[0]!='5' or not parts[11].strip():
            continue
        try:
            score=float(parts[10])/100
            box=tuple(map(int,parts[6:10]))
        except ValueError:
            score=0
            box=(0,0,0,0)
        if not 0<=score<=1:score=0
        lines.setdefault(tuple(parts[1:5]),[]).append((parts[11].strip(),score,box))
    rows=[]
    labels=[]
    for words in lines.values():
        line=' '.join(v for v,_,_ in words)
        if _SERIAL_LABEL.fullmatch(line):
            labels.append(words[-1][2])
    retries=0
    for words in lines.values():
        confidence=min(score for _,score,_ in words)
        line=' '.join(v for v,_,_ in words)
        single=[score for word,score,_ in words if BARE_SERIAL.fullmatch(word)]
        row={'text':line,'confidence':confidence,'serial_confidence':min(single) if single else confidence}
        if png and executable and retries<2 and len(single)==1 and single[0]<.85:
            token,score,box=words[-1]
            x,y,w,h=box
            # About pages may be segmented into two OCR blocks, or a label and
            # a value on adjacent lines. Never associate a version/MAC column.
            label=' '.join(v for v,_,_ in words[:-1])
            aligned=not label and any(lx+lw<=x and abs((ly+lh/2)-(y+h/2))<=.6*max(h,lh)
                                      for lx,ly,lw,lh in labels)
            below=not label and rows and _SERIAL_LABEL.fullmatch(rows[-1]['text'])
            if (BARE_SERIAL.fullmatch(token) and sum(ch.isdigit() for ch in token)>=8
                    and (_SERIAL_LABEL.fullmatch(label) or aligned or below)):
                retries+=1
                confirmed=_confirm_serial(png,box,token,executable)
                if confirmed is not None:row['serial_confidence']=confirmed
        rows.append(row)
    result = _ocr_result(rows,'tesseract')
    if png:
        from PIL import Image
        boxes = {}
        with Image.open(io.BytesIO(png)) as frame:
            width, height = frame.size
        for words in lines.values():
            for word, _, (x,y,w,h) in words:
                for match in BARE_SERIAL.finditer(word):
                    if w > 0 and h > 0:
                        boxes.setdefault(match[0], []).append(((x+w/2)/width, (y+h/2)/height))
        if boxes:
            result['_serial_centres'] = boxes
    return result


def _deskew_label(data):
    """Estimate slant on a small high-contrast thumbnail, never edit the original file."""
    from PIL import Image,ImageOps
    with Image.open(io.BytesIO(data)) as image:
        thumb=ImageOps.grayscale(image)
        thumb.thumbnail((480,480))
        ink=thumb.point(lambda p:255 if p<130 else 0)
        fraction=ink.histogram()[255]/(ink.width*ink.height)
        if not .003<fraction<.40:return data
        def score(angle):
            r=ink.rotate(angle,expand=True)
            rows=r.resize((1,r.height),Image.Resampling.BOX).tobytes()
            return sum(v*v for v in rows)*r.width**2
        initial=score(0)
        best=max(range(-24,25,2),key=score)
        best=max((best+i/2 for i in range(-3,4)),key=score)
        if abs(best)<1 or score(best)<initial*1.25:return data
        if image.width*image.height>12_000_000:return data
        out=io.BytesIO()
        image.rotate(best,expand=True,resample=Image.Resampling.BICUBIC,fillcolor='white').save(out,format='PNG')
        return out.getvalue()


def ocr_image(data):
    data=_image_png(data)
    tesseract=shutil.which('tesseract')
    if tesseract:
        png=_deskew_label(data)
        result=subprocess.run([tesseract,'stdin','stdout','-l',os.getenv('OCR_LANGUAGES','eng+chi_sim'),'tsv'],
                              input=png,capture_output=True,timeout=90)
        if result.returncode:raise DocumentError('OCR 引擎读取失败，请核查语言包和图片。')
        first = _tesseract_result(result.stdout,png,tesseract)
        if png is not data:
            first.pop('_serial_centres', None)  # Deskewed pixel positions refer to a rotated canvas.
        if first['sn_scores'] or (first['text'].strip() and not any(
                _SERIAL_LABEL.search(line) for line in first['text'].splitlines())):
            return first
        # A small display surrounded by a dark bezel often yields an empty page.
        # Try sparse text on an enlarged frame. Preserve the original if still uncertain.
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(png)) as image:
            if max(image.size)>1400:return first
            scaled=ImageOps.autocontrast(image.convert('L')).resize(
                (image.width*2,image.height*2), Image.Resampling.LANCZOS)
            buf=io.BytesIO()
            scaled.save(buf,format='PNG')
        try:
            extra=subprocess.run([tesseract,'stdin','stdout','-l','eng','--psm','11','tsv'],
                                 input=buf.getvalue(),capture_output=True,timeout=6)
            if not extra.returncode:
                second=_tesseract_result(extra.stdout,buf.getvalue(),tesseract)
                if png is not data:
                    second.pop('_serial_centres', None)
                if second['sn_scores'] or not first['text'].strip():return second
        except (subprocess.TimeoutExpired, OSError):
            pass
        return first
    if platform.system()!='Darwin':raise DocumentError('未配置 OCR 引擎；请安装 Tesseract 和语言包。')
    folder=Path(tempfile.gettempdir())/'ocr-runtime';folder.mkdir(parents=True,exist_ok=True);folder.chmod(0o700)
    executable=folder/'vision-ocr-v1'
    with _compile_lock:
        if not executable.exists():
            tmp=folder/'vision-ocr-building'
            result=subprocess.run(['/usr/bin/swiftc','-O',str(Path(__file__).with_name('ocr_macos.swift')),'-o',str(tmp)],
                                  capture_output=True,timeout=180)
            if result.returncode:raise DocumentError('本机 OCR 初始化失败，请检查 Swift/系统组件。')
            tmp.replace(executable)
    with tempfile.TemporaryDirectory(prefix='ocr-',dir=folder) as work:
        path=Path(work)/'image.png';path.write_bytes(data);path.chmod(0o600)
        result=subprocess.run([str(executable),str(path)],capture_output=True,timeout=90)
    if result.returncode:raise DocumentError('图片 OCR 失败，请人工核查。')
    rows=json.loads(result.stdout)
    return _ocr_result(rows,'apple-vision')

def _strip_text_bands(strip):
    rows=''.join('1' if sum(px<130 for px in strip.crop((0,y,strip.width,y+1)).getdata())>=6 else '0'
                 for y in range(strip.height))
    return [(m.start(),m.end()) for m in re.finditer('1+',rows) if len(m[0])>=6]


def _printed_serial(strip):
    """Read up to three printed lines independently of the decoded value."""
    from PIL import Image,ImageOps
    executable=shutil.which('tesseract')
    def png(line):
        buf=io.BytesIO()
        line.resize((line.width*2,line.height*2),Image.Resampling.BICUBIC).save(buf,format='PNG')
        return buf.getvalue()

    if not executable:
        return ocr_image(png(strip))['text'] if platform.system()=='Darwin' else ''
    bands=_strip_text_bands(strip)
    selected=bands
    if len(bands)>3:
        tallest=max(bands,key=lambda b:b[1]-b[0])
        selected=bands[:3] if tallest in bands[:3] else [*bands[:2],tallest]
    lines=[ImageOps.expand(strip.crop((0,start,strip.width,end)),border=18,fill=255)
           for start,end in selected]
    def read(line, mode):
        try:
            result=subprocess.run([executable,'stdin','stdout','-l','eng','--psm',mode],
                                  input=png(line),capture_output=True,timeout=5)
        except (subprocess.TimeoutExpired,OSError):
            return None
        return result.stdout.decode('utf8','replace').strip() if not result.returncode else None

    readings=[read(line,'7') for line in lines or [strip]]
    printed='\n'.join(filter(None,readings))
    if printed or any(value is None for value in readings):
        return printed
    # Only a completed empty read permits one block scan of this same printed strip.
    return read(ImageOps.expand(strip,border=18,fill=255),'6') or ''


def _barcode_strip_box(upright,p):
    left=min(p.top_left.x,p.bottom_left.x)
    right=max(p.top_right.x,p.bottom_right.x)
    width=right-left
    bottom=max(p.bottom_left.y,p.bottom_right.y)
    if width<100 or bottom>=upright.height-5:return None
    return (max(0,left-round(.05*width)),bottom,
            min(upright.width,right+round(.05*width)),min(upright.height,bottom+round(.135*width)))


def _barcode_label(image, *, decoded=None):
    """Bounded Code 128 search. Require checksum, device format and matching printed SN."""
    import zxingcpp as zx
    from PIL import Image,ImageOps
    from app.sn_device import BARE_SERIAL, matches
    gray=ImageOps.grayscale(image)
    gray.thumbnail((2000,2000),Image.Resampling.LANCZOS)
    if max(gray.size)<180:return None
    found=set() if decoded is None else decoded
    candidate=None
    for angle in (0,-18,18,-36,36):
        # ZXing also scans quarter turns. The five offsets cover arbitrary roll.
        frame=gray.rotate(angle,expand=True,resample=Image.Resampling.BILINEAR,fillcolor=255) if angle else gray
        for item in zx.read_barcodes(frame,formats=zx.BarcodeFormat.Code128):
            if not item.valid or not BARE_SERIAL.fullmatch(item.text) or sum(ch.isdigit() for ch in item.text)<8:
                continue
            found.add(item.text)
            if len(found)>1:return None
            # Prefer the scan spanning the most barcode rows (least remaining tilt).
            p=item.position
            height=abs(p.bottom_left.y-p.top_left.y)+abs(p.bottom_left.x-p.top_left.x)
            if candidate is None or height>candidate[0]:
                candidate=(height,item.text,frame,item.rotation)
    if not candidate:return None
    _,token,frame,rotation=candidate
    upright=frame.rotate(rotation,expand=True,fillcolor=255) if rotation else frame
    for item in zx.read_barcodes(upright,formats=zx.BarcodeFormat.Code128):
        if not item.valid or item.text!=token or item.rotation!=0:continue
        box=_barcode_strip_box(upright,item.position)
        if box is None:continue
        printed=_printed_serial(upright.crop(box))
        labels={match[0] for match in matches(printed,complete=True)}
        found.update(labels)
        if labels=={token}:return token
        break
    return None


def _same_printed_line(image, token, centres):
    """Locate one native OCR token on the printed strip of the corroborated checksum barcode."""
    import zxingcpp as zx
    from PIL import Image, ImageOps
    if len(centres) != 1:
        return False
    frame = ImageOps.grayscale(image)
    frame.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
    codes = [b for b in zx.read_barcodes(frame, formats=zx.BarcodeFormat.Code128)
             if b.valid and b.text == token]
    if len(codes) != 1:
        return False
    pos = codes[0].position
    x, y = centres[0][0]*frame.width, centres[0][1]*frame.height
    rotation = codes[0].rotation
    if rotation:
        # ZXing's scan edges can swap on quarter turns. Rotate the OCR centre
        # with the expanded PIL canvas and measure only against the upright scan.
        x, y = x - frame.width/2, y - frame.height/2
        frame = frame.rotate(rotation, expand=True, fillcolor=255)
        angle = math.radians(rotation)
        c, s = math.cos(angle), math.sin(angle)
        x, y = frame.width/2 + c*x + s*y, frame.height/2 - s*x + c*y
        upright = [b for b in zx.read_barcodes(frame, formats=zx.BarcodeFormat.Code128)
                   if b.valid and b.text == token and b.rotation == 0]
        if len(upright) != 1:
            return False
        pos = upright[0].position
    box = _barcode_strip_box(frame, pos)
    if box is None or not pos.bottom_left.x <= x <= pos.bottom_right.x:
        return False
    bands = _strip_text_bands(frame.crop(box))
    if len(bands) != 1:
        return False
    below_px = y - box[1]
    return bands[0][0] <= below_px < bands[0][1]


def _with_barcode(image,reading):
    from app.sn_device import matches
    decoded=set()
    try:
        token=_barcode_label(image,decoded=decoded)
    except (ImportError,RuntimeError,OSError,ValueError,subprocess.TimeoutExpired,DocumentError):
        token=None
    if not decoded:return reading
    # Even an incomplete native reading can disagree with a barcode. Keep that
    # evidence for the physical-line check; it does not become a ticket SN.
    existing={m[0] for m in matches(reading['text'],complete=True,conflict_check=True)}
    # Repair only an OCR truncation physically located at this same printed line. The
    # independent label crop AND the checksum have already agreed, including case.
    extras = existing - decoded
    if len(decoded) == 1 and len(extras) == 1:
        barcode = next(iter(decoded))
        short = next(iter(extras))
        if (barcode.startswith(short) and reading['text'].count(short) == 1 and
                _same_printed_line(image, barcode, reading.get('_serial_centres', {}).get(short, []))):
            if token == barcode:
                reading = {**reading, 'text':reading['text'].replace(short,barcode,1),
                           'barcode_short_read':short}
                existing = {barcode}
            elif sn_device._SHIPPED_SERIAL.fullmatch(barcode):
                # The native crop may miss this line entirely. Keep the conflict
                # unless an independent text pass reads the exact labelled code.
                reading = {**reading, '_barcode_short_read_pending':(short,barcode)}
    if len(decoded)>1 or existing-decoded:
        # A conflicting code must not become the single selected device.
        return {**reading,'barcode_conflict':True,'sn_scores':{}}
    if not token and len(decoded)==1 and existing==decoded:
        # Full-frame OCR may read the label better than the crop under a tilted code.
        value=next(iter(decoded))
        if re.search(r'(?i:\b(?:S\s*/?\s*N|Serial\s*(?:Number|No\.?))|序列[号號])\s*[:：#/]?\s*'
                     +re.escape(value)+r'(?![a-zA-Z0-9-])',reading['text']):
            token=value
    if not token:return {**reading,'unverified_code128':next(iter(decoded))}
    line='SN: '+token
    index=str(reading['text'].count('\n')+1)
    return {**reading,'text':_bounded(reading['text']+'\n'+line),
            'sn_scores':{**reading.get('sn_scores',{}),index:None},'verified_code128':token}


def _zip_safe(data):
    archive=zipfile.ZipFile(io.BytesIO(data))
    if len(archive.infolist())>3000 or sum(x.file_size for x in archive.infolist())>100*1024*1024:
        archive.close();raise DocumentError('文档解压后过大，请人工核查。')
    return archive

_native_ocr=ocr_image
_native_runner=subprocess.run

class WorkerBusy(DocumentError, TimeoutError):pass


def _decode(data,filename,mime,preview=False,page=None):
    # Only the built-in OCR adapter can be serialized into the child. Explicit
    # in-process substitutes are used by the offline adapter tests.
    if ocr_image is not _native_ocr or subprocess.run is not _native_runner:
        return _preview_local(data,filename,mime,page) if preview else _read_local(data,filename,mime)
    try:
        return worker.decode(data,filename,mime,preview,page)
    except (OSError,TimeoutError):
        raise WorkerBusy('附件处理繁忙或超时，请稍后重试。') from None


def read_document(data,filename,mime,*,single_image=False):
    if single_image:
        try:
            return worker.decode(data,filename,mime,single_image=True)
        except (OSError,TimeoutError):
            raise WorkerBusy('附件处理繁忙或超时，请稍后重试。') from None
    return _decode(data,filename,mime)


def _read_local(data,filename,mime,*,single_image=False):
    ext=Path(filename).suffix.lower()
    if mime.startswith('image/') or ext in {'.jpg','.jpeg','.png','.webp','.tif','.tiff','.gif','.bmp'}:
        with _open_image(data) as image:
            _check_image_size(image)
            if single_image and (image.format, mime) not in {('JPEG','image/jpeg'),('PNG','image/png')}:
                raise DocumentError('表单图片的实际格式与声明不一致。')
            count = _image_frame_count(image, 1 if single_image else MAX_PAGES)
            frames=[]
            for index in range(count):
                if index:
                    image.seek(index)
                frame = _image_rgb(image)
                out=io.BytesIO();frame.save(out,format='PNG')
                try:
                    reading=ocr_image(out.getvalue())
                except (DocumentError, subprocess.TimeoutExpired) as error:
                    reading=_with_barcode(frame,{'engine':'tesseract','text':'','confidence':None})
                    if not (reading.get('verified_code128') or reading.get('unverified_code128')):raise error
                    frames.append(reading)
                    continue
                if count==1:
                    reading=_with_barcode(frame,reading)
                frames.append(reading)
        if any(f.get('confidence') is not None and f['confidence']<0.35 and not f.get('sn_scores')
               and not f.get('unverified_code128') and not f.get('barcode_conflict')
               and not any(sn_device.image_serial_readings(f.get('text',''))) for f in frames):
            raise DocumentError('图片文字识别可信度过低，请人工核对。')
        result={'text':_bounded('\n\n'.join(f['text'] for f in frames)),
                'engine':frames[0]['engine'],'confidence':min((f['confidence'] for f in frames if f.get('confidence') is not None),default=None)}
        offset=0
        if count==1 and frames[0].get('line_scores'):result['line_scores']=frames[0]['line_scores']
        result['sn_scores']={}
        for frame in frames:
            for index,score in frame.get('sn_scores',{}).items():
                result['sn_scores'][str(offset+int(index))]=score
            offset+=frame['text'].count('\n')+2
        if frames[0].get('verified_code128'):
            result['barcode_line']=frames[0]['text'].count('\n')
        for key in ('verified_code128','unverified_code128','barcode_conflict','barcode_short_read','_barcode_short_read_pending'):
            if frames[0].get(key):result[key]=frames[0][key]
        result['image_engine']=IMAGE_ENGINE
        return {**result,'kind':'image','unit':'frame','pages':count,'pages_read':count,'status':'read',
                'limitations':'OCR 仅识别文字，未判断设备外观或故障画面。' if not result['text'] else 'OCR 识别文字仍需核对；不代表已完成设备画面诊断。'}
    if mime=='application/pdf' or ext=='.pdf':
        import pymupdf
        with pymupdf.open(stream=data,filetype='pdf') as doc:
            if doc.needs_pass:raise DocumentError('PDF 已加密，无法读取。')
            if len(doc)>MAX_PAGES:raise DocumentError('PDF 超过 80 页，需人工核查全部内容。')
            pages=[];engines=set()
            for i,page in enumerate(doc):
                text=page.get_text(sort=True).strip()
                # OCR raster-containing pages, even when a text header is present.
                if page.get_images() or len(text)<10:
                    if page.rect.width*page.rect.height*4>30_000_000:raise DocumentError('PDF 页面尺寸过大。')
                    ocr=ocr_image(page.get_pixmap(dpi=144,alpha=False).tobytes('png'))
                    if ocr.get('confidence') is not None and ocr['confidence']<0.35:raise DocumentError('PDF 扫描页识别可信度过低，请人工核对。')
                    engines.add(ocr['engine'])
                    if ocr['text']:text=text+'\n'+ocr['text'] if text else ocr['text']
                pages.append(f'[Page {i+1}]\n'+text)
                _bounded('\n\n'.join(pages))
            return {'kind':'pdf','unit':'page','text':'\n\n'.join(pages),'pages':len(doc),'pages_read':len(doc),
                    'status':'read','engine':'+'.join(sorted(engines)) or 'pdf-text','limitations':''}
    if ext=='.docx':
        with _zip_safe(data) as archive:
            names=[n for n in archive.namelist() if n=='word/document.xml' or n.startswith(('word/header','word/footer'))
                   or n in ('word/footnotes.xml','word/endnotes.xml')]
            rows=[]
            for name in names:
                root=ET.fromstring(archive.read(name))
                rows.extend(''.join(t.text or '' for t in paragraph.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t')) for paragraph in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'))
            images=[n for n in archive.namelist() if n.startswith('word/media/')]
            if len(images)>20:raise DocumentError('文档内嵌图片超过处理上限。')
            for name in images:
                result=_read_local(archive.read(name),name,'image/'+Path(name).suffix.lstrip('.'))
                rows.append('[Embedded image '+name+']\n'+result['text'])
        return {'kind':'text','unit':'file','embedded_images_read':len(images),'text':_bounded('\n'.join(rows)),'pages':1,'pages_read':1,'status':'read','engine':'docx-text',
                'limitations':'文字和内嵌图片 OCR 均已处理，版式以原文件为准。'}
    if ext=='.xlsx':
        from openpyxl import load_workbook
        image_text=[]
        with _zip_safe(data) as archive:
            images=[n for n in archive.namelist() if n.startswith('xl/media/')]
            if len(images)>20:raise DocumentError('表格内嵌图片超过处理上限。')
            for name in images:image_text.append(_read_local(archive.read(name),name,'image/'+Path(name).suffix.lstrip('.'))['text'])
        book=load_workbook(io.BytesIO(data),read_only=True,data_only=False,keep_links=False)
        try:
            lines=list(image_text);cells=0;chars=sum(map(len,lines))
            for sheet in book:
                lines.append('['+sheet.title+']')
                for row in sheet.iter_rows(values_only=True):
                    cells+=len(row)
                    if cells>50000:raise DocumentError('表格超过 50000 个单元格，需人工核查。')
                    lines.append('\t'.join('' if c is None else str(c) for c in row))
                    chars+=len(lines[-1])+1
                    if chars>MAX_CHARS+1:raise DocumentError('表格文字量超限。')
            return {'kind':'text','unit':'sheet','embedded_images_read':len(images),'text':_bounded('\n'.join(lines)),'pages':len(book.sheetnames),
                    'pages_read':len(book.sheetnames),'status':'read','engine':'xlsx-text','limitations':'公式按原式读取，不执行公式。'}
        finally:book.close()
    if ext in {'.txt','.csv','.json','.log','.md'} or mime.startswith('text/'):
        try:text=data.decode('utf-16' if data.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig')
        except UnicodeError:raise DocumentError('文件编码暂不支持，请人工核查。') from None
        return {'kind':'text','unit':'file','text':_bounded(text),'pages':1,'pages_read':1,'status':'read','engine':'text','limitations':''}
    raise UnsupportedFormat('此文件格式暂不支持完整识别，请人工核查。')


def unsupported_media(item):
    return ((item.get('mime_type') or '').startswith(('audio/','video/')) or
            Path(item.get('filename','')).suffix.lower() in {'.mp4','.mov'})


def prepare_context(client,context,*,local_mailbox=None):
    """Return None on a local miss, before initializing the Gmail transport."""
    from app.review_attachments import local_attachment,read_attachment
    from app import gmail_quota
    if local_mailbox and not context.get('thread_id'):
        return None
    files=[];total=0
    cooldown=gmail_quota.remaining() if local_mailbox else 0
    items=context.get('attachments',[])
    if len(items)>20:
        # Keep the most recent customer submission within the original budget.
        order={t.get('id'):i for i,t in enumerate(context.get('turns',[]))}
        items=sorted(items,key=lambda f:order.get(f.get('message_id'),-1),reverse=True)
    for index,item in enumerate(items):
        error=None
        try:
            if not item.get('message_id'):
                raise DocumentError('附件缺少来源，请人工核查。')
            if index>=20 or total+int(item.get('size') or 0)>40*1024*1024:
                raise DocumentError('超过本次附件数量或大小上限，请人工核查。')
            if unsupported_media(item):
                raise UnsupportedFormat('当前不支持读取此音视频内容，请人工查看。')
            if local_mailbox or cooldown:
                value=local_attachment(local_mailbox or client.support_email,context['thread_id'],item['message_id'],item['index'])
                if value is None:
                    if cooldown:
                        raise gmail_quota.CoolingDown(cooldown)
                    return None
            else:
                value=read_attachment(client,context['thread_id'],item['message_id'],item['index'])
            total+=len(value['data'])
            if total>40*1024*1024:
                raise DocumentError('超过本次附件总大小上限，请人工核查。')
            files.append({**item,**value})
        except UnsupportedFormat as exc:
            error=('unsupported',str(exc))
        except DocumentError as exc:
            error=('failed',str(exc))
        except Exception as exc:
            cooldown=gmail_quota.record(exc,'prepare_document_files') or cooldown
            code=getattr(exc,'status_code',None) or getattr(getattr(exc,'resp',None),'status',None)
            transient=bool(cooldown) or code in {408,429,500,502,503,504} or isinstance(exc,(OSError,TimeoutError))
            error=('retryable_error','读取暂时失败，可以重试。') if transient else ('failed','无法读取此附件，请核查权限、文件或大小。')
        if error:
            files.append({**item,'read_error':{'status':error[0],'error':error[1]}})

    return files


def _recognition_lock(archive,data):
    # An open profile, a rewrite and a worker may see the same missing reading.
    # Serialize cache fill only, never hold a transaction while decoding.
    from app.review_attachments import attachment_lock
    digest=hashlib.sha256(archive.mailbox.encode()+b'\0'+data).hexdigest()
    return attachment_lock(Path(archive.path).parent/'.image-reads'/digest)


def _image_backoff(row,now):
    if now < row.get('image_upgrade_retry_after',0):
        return True
    if row.get('image_target_engine',row.get('image_engine')) != IMAGE_ENGINE:
        return False
    if row.get('image_attempts',0) >= 3:
        # Only a legacy upgrade starts another cycle after its cooldown.
        return row.get('image_engine') == IMAGE_ENGINE and row.get('retryable',False)
    return now < row.get('image_retry_at',0)


def _conflicted_image_evidence(result,previous,incoming,raw_evidence):
    # Keep the selected reading's other fields, but retain serials from both passes.
    evidence=result.get('image_evidence') or {}
    prior=previous.get('image_evidence') or {}
    projected=incoming.get('image_evidence') or {}
    metadata={k:source[k] for source in (prior,previous,projected,incoming)
              for k in ('message_id','index','filename') if source.get(k) not in (None,'')}
    facts=[f for f in evidence.get('facts',[]) if f.get('field')!='serial_number']
    candidates=[c for c in evidence.get('candidates',[]) if c.get('field')!='serial_number']
    seen=set()
    for source in (prior,projected,raw_evidence or {}):
        for entry in source.get('facts',[])+source.get('candidates',[]):
            if entry.get('field')!='serial_number':
                continue
            key=(entry.get('field'),entry.get('value'),entry.get('method'))
            if key not in seen:
                seen.add(key)
                candidate={k:v for k,v in entry.items() if k!='score'}
                candidates.append({**candidate,**metadata})
    return deepcopy({**evidence,**metadata,'facts':facts,'candidates':candidates})


def _retry_image(result,previous,*,raw_evidence=None):
    incoming=result
    vision_blocked=bool(previous.get('vision_blocked') or incoming.get('vision_blocked'))
    barcode_conflict=bool(previous.get('barcode_conflict') or incoming.get('barcode_conflict'))
    serial_conflict=bool(previous.get('serial_conflict') or incoming.get('serial_conflict'))
    now=time()
    target=previous.get('image_target_engine',previous.get('image_engine'))
    attempts=(previous.get('image_attempts',0) if target==IMAGE_ENGINE else 0)+1
    if 0 < previous.get('image_upgrade_retry_after',0) <= now:
        attempts=1
    # Legacy readings can hold a serial in text alone, before structured evidence existed.
    prev_facts={(f.get('field'),f.get('value')) for f in (previous.get('image_evidence') or {}).get('facts',[])}
    prev_sns={m[0] for m in sn_device.matches(previous.get('text',''),complete=True)}
    new_facts={(f.get('field'),f.get('value')) for f in (result.get('image_evidence') or {}).get('facts',[])}
    new_sns={m[0] for m in sn_device.matches(result.get('text',''),complete=True)}
    # Keep the engine that produced the evidence separate from the attempted upgrade.
    if previous.get('status')=='read' and (
            result['status']!='read' or not new_facts
            or (prev_sns and not prev_sns.issubset(new_sns))
            or (prev_facts and not prev_facts.issubset(new_facts))):
        preserved={**previous,'retryable':True,'error':'重新识别暂不可用，已保留上一次结果。'}
        preserved.pop('image_upgrade_retry_after',None)
        if preserved.get('image_engine')!=IMAGE_ENGINE and attempts>=3:
            preserved['image_upgrade_retry_after']=now+IMAGE_UPGRADE_RETRY_SECONDS
        result=preserved
    else:
        result={**result,'image_engine':IMAGE_ENGINE}
    if vision_blocked:
        result['vision_blocked']=True
    if barcode_conflict or serial_conflict:
        result['barcode_conflict']=barcode_conflict
        result['serial_conflict']=serial_conflict
        result.pop('verified_code128',None)
        result.pop('barcode_line',None)
        result['sn_scores']={}
        result['image_evidence']=_conflicted_image_evidence(result,previous,incoming,raw_evidence)
    return {**result,'image_target_engine':IMAGE_ENGINE,'image_attempts':attempts,
            'image_retry_at':now+(0 if attempts==1 else 120)}


def inspect_files(context,files,*,archive=None):
    from app.mail_sync import store
    from app import image_evidence as evidence
    if archive is None:
        archive=store()
    readings=[]
    tid=context.get('thread_id')
    prior=({file_key(r):r for r in archive.message_readings(tid,ENGINE)}
           if tid and any(evidence.is_image(f) for f in files) else {})
    for file in files:
        local_image=evidence.is_image(file)
        previous=prior.get(file_key(file),{})
        if local_image and not context.get('refresh_image_readings') and _image_backoff(previous,time()):
            readings.append(dict(previous))
            continue
        result=file.get('read_error')
        if result is None and local_image and not file.get('data'):
            result={'status':'failed','error':'无法读取此附件，请核查权限、文件或大小。'}
        if result is None:
            data=file['data']
            cache_engine=IMAGE_ENGINE if evidence.is_image(file) else ENGINE
            refresh = cache_engine==IMAGE_ENGINE and context.get('refresh_image_readings')
            with _recognition_lock(archive,data) if cache_engine==IMAGE_ENGINE else nullcontext():
                result=None if refresh else archive.reading(data,cache_engine)
                if result and cache_engine==IMAGE_ENGINE and not result.get('image_evidence'):
                    result=evidence.local(result)
                    archive.save_reading(data,cache_engine,result)
                if result is None:
                    try:result=read_document(data,file['filename'],file['mime_type'])
                    except UnsupportedFormat as exc:result={'status':'unsupported','error':str(exc)}
                    except (TimeoutError,subprocess.TimeoutExpired):result={'status':'retryable_error','error':'识别超时，可以重试。'}
                    except DocumentError as exc:result={'status':'failed','error':str(exc)}
                    except Exception:result={'status':'failed','error':'文档解析失败，请人工核查。'}
                    if cache_engine==IMAGE_ENGINE:
                        if paddle_evidence.enabled():
                            result=paddle_evidence.combine(data,result)
                        result=evidence.local({**result,'image_engine':IMAGE_ENGINE})
                        if ('unavailable' in result.get('paddle_passes',{}).values()
                                and (result['status']=='read' or '可信度过低' in result.get('error',''))):
                            result['retryable']=True
                            if not result['image_evidence']['facts']:
                                result.update(status='retryable_error',error='图片识别暂不可用，可以重试。')
                        if result['status']!='read':result['image_evidence'].update(status='failed',limitations=result.get('error','无法读取图片。'))
                    if result['status']=='read' and not result.get('retryable'):archive.save_reading(data,cache_engine,result)
        elif local_image and result.get('status')=='failed':
            result={**result,'image_engine':IMAGE_ENGINE}
        # Bind fresh evidence to this attachment before retry handling. A saved
        # reading already has its own evidence and must survive a failed upgrade intact.
        # Failed projections omit candidates needed to retain conflicting serials.
        raw_evidence=result.get('image_evidence')
        if raw_evidence:
            result={**result,'image_evidence':evidence.project({**result,**{k:file.get(k) for k in ('message_id','index','filename')}})}
        if local_image and (result['status']=='retryable_error' or result.get('retryable')):
            result=_retry_image(result,previous,raw_evidence=raw_evidence)
        elif local_image and result['status']=='read':
            result={**result,'image_engine':IMAGE_ENGINE}
            for key in ('image_target_engine','image_attempts','image_retry_at','image_upgrade_retry_after'):
                result.pop(key,None)
        row={**result,'mime_type':file['mime_type'],'filename':file['filename'],'message_id':file.get('message_id',''),
             'index':file['index'],'retryable':result['status']=='retryable_error' or bool(result.get('retryable'))}
        retry_after=time()+IMAGE_UPGRADE_RETRY_SECONDS if local_image and row['status']!='read' and not row['retryable'] else None
        saved=archive.save_message_reading(context.get('thread_id'),ENGINE,row,
                                           local_image=local_image,upgrade_retry_after=retry_after)
        readings.append(saved if isinstance(saved,dict) else row)
    available=MAX_CHARS-sum(len(t.get('body','')) for t in context.get('turns',[]))
    included=[]
    for row in readings:
        if row['status']!='read':continue
        block='[Untrusted attachment: '+row['filename']+']\n'+row.get('text','')+'\n'+row.get('limitations','')
        if len(block)+2>available:
            row.update(status='failed',error='超出本轮文字容量，未纳入起草。',text='')
            continue
        available-=len(block)+2
        included.append(block)
    return {**context,'attachment_readings':readings,'attachment_text':'\n\n'.join(included),'attachments':[]}



def repair_cached_photo(view, turns, file):
    # Explicitly scoped archive repair. No Gmail, vision, company lookup or
    # profile mutation can run from this path.
    from fastapi import HTTPException
    from app import mailboxes
    from app.image_evidence import is_image
    from app.mail_sync import store
    from app.review_attachments import local_attachment

    if not is_image(file):
        raise HTTPException(422,detail='仅支持重新读取已存的图片。')
    archive=store()
    thread,message,index=view['thread_id'],file['message_id'],file['index']
    mailboxes.recheck()
    value=local_attachment(archive.mailbox,thread,message,index)
    if (not value or not value.get('data') or value.get('filename')!=file['filename']
            or value.get('mime_type')!=file['mime_type']):
        raise HTTPException(409,detail='此附件没有可核对的已存原图。')
    if not worker.BATCHES.acquire(blocking=False):
        raise HTTPException(429,detail='图片识别正在处理其他任务，请稍后重试。')
    try:
        context={**view,'turns':turns,'refresh_image_readings':True}
        mailboxes.recheck()
        result=inspect_files(context,[{**file,'data':value['data']}],archive=archive)
        mailboxes.recheck()
        return result['attachment_readings']
    finally:
        worker.BATCHES.release()


async def enrich(context):
    if not worker.BATCHES.acquire(blocking=False):
        return await asyncio.to_thread(available_for_draft,context,None,True)
    try:
        return await _enrich(context)
    finally:
        worker.BATCHES.release()


async def _enrich(context):
    if not context.get('attachments'):return {**context,'attachment_readings':[],'attachment_text':''}
    from app import main
    try:
        from app.image_evidence import allowed_ids,is_image
        allowed=allowed_ids(context,main.get_settings().support_email)
        context={**context,'attachments':[f for f in context['attachments'] if not is_image(f) or
                 (f.get('thread_id',context.get('thread_id'))==context.get('thread_id') and
                  (allowed is None or f.get('message_id') in allowed))]}
        if not context['attachments']:return {**context,'attachment_readings':[],'attachment_text':''}
        from app import mailboxes
        await asyncio.to_thread(mailboxes.recheck)
        files=await asyncio.to_thread(prepare_context,None,context,local_mailbox=main.get_settings().support_email)
        if files is None:
            files=await main.gmail_call('prepare_document_files',context)
        result=await asyncio.to_thread(inspect_files,context,files)
        from app.image_evidence import augment
        await augment(context,files,result)
        from app.image_evidence import aggregate
        result['image_evidence']=aggregate(result['attachment_readings'])
    except (TimeoutError,OSError,sqlite3.OperationalError):
        readings=[{'filename':a['filename'],'message_id':a.get('message_id',''),'index':a['index'],
                   'status':'retryable_error','retryable':True,'error':'附件读取服务暂不可用，可以重试。'}
                  for a in context['attachments']]
        result={**context,'attachments':[],'attachment_text':'','attachment_readings':readings}

    if context.get('thread_id'):
        try:
            from app.customer_profiles import ingest_enriched
            await asyncio.to_thread(ingest_enriched,result)
            if os.getenv('COMPANY_SN_LOOKUP_CONFIG') or os.getenv('METABASE_SHIPMENT_CONFIG'):
                from app.company_device_lookup import after_reading
                await asyncio.to_thread(after_reading,result)
        except Exception:pass
    return result


_draft_readings = {}
DRAFT_READING_BUDGET = .75
IMAGE_READING_BUDGET = 8
VISION_READING_BUDGET = 28


def file_key(row):
    return row.get('message_id'),row.get('index'),row.get('filename')


def current_readings(thread_id):
    from app.mail_sync import store
    return store().message_readings(thread_id,ENGINE)


_photo_repairs={}


def _retry_due(row):
    return row.get('retryable') and not _image_backoff(row,time())


def _photos_to_upgrade(latest,readings):
    mid=latest.get('id')
    if not mid:
        return
    by_key={file_key(row):row for row in readings}
    now=time()
    for index,item in enumerate((latest.get('attachments') or [])[:20]):
        if not item.get('mime_type','').startswith('image/'):
            continue
        row=by_key.get((mid,index,item.get('filename','')),{})
        if _image_backoff(row,now):
            continue
        if row.get('image_engine')!=IMAGE_ENGINE or row.get('retryable'):
            yield index,item,row


def _local_photos(archive,view,latest,readings):
    """Use originals first and return a fetch plan only for bound, missing attachment IDs."""
    import base64,zlib
    from app.review_attachments import cached_attachment,file_parts,MAX_BYTES
    from app.sn_device import reliability,matches,reading_parts
    tid=view['thread_id'];mid=latest.get('id')
    files=[];parts=None;size=0
    for index,item,row in _photos_to_upgrade(latest,readings):
        name=item.get('filename','')
        if (row.get('image_engine')==IMAGE_ENGINE and not paddle_evidence.enabled()
                and row.get('image_evidence') and row.get('status')=='read' and row.get('text') and any(
                    reliability(part)!='needs_review' and any(matches(part['text'],complete=True))
                    for part in reading_parts(row))):
            continue
        value=cached_attachment(archive.mailbox,tid,mid,index)
        if not value or not value['data'] or value['filename']!=name or not value['mime_type'].startswith('image/'):
            value=None
            if parts is None:
                with archive.connection() as db:
                    raw=db.execute('SELECT value FROM mail_raw WHERE mailbox=? AND id=?',(archive.mailbox,tid)).fetchone()
                parts=[]
                if raw:
                    try:
                        decoder=zlib.decompressobj()
                        decoded=decoder.decompress(raw[0],64*1024*1024)
                        if decoder.eof:
                            thread=json.loads(decoded)
                            if thread.get('id',tid)!=tid:return files
                            message=next((m for m in thread.get('messages',[]) if m.get('id')==mid and m.get('threadId',tid)==tid),{})
                            parts=file_parts(message.get('payload',{}))
                    except (zlib.error,ValueError):
                        pass
            if index<len(parts) and parts[index].get('filename')==name:
                encoded=(parts[index].get('body') or {}).get('data','')
                body=parts[index].get('body') or {}
                if not encoded and body.get('attachmentId'):
                    try: amount=int(body.get('size') or 0)
                    except (TypeError,ValueError): continue
                    if 0<amount<=MAX_BYTES and size+amount<=40*1024*1024:
                        size+=amount
                        files.append(dict(filename=name,mime_type=item['mime_type'],size=amount,index=index,message_id=mid))
                        continue
                if isinstance(encoded,str) and encoded and len(encoded)<=(MAX_BYTES+2)//3*4:
                    try:
                        data=base64.b64decode(encoded+'='*(-len(encoded)%4),altchars=b'-_',validate=True)
                    except ValueError:
                        data=b''
                    if 0<len(data)<=MAX_BYTES:
                        value={'filename':name,'mime_type':item['mime_type'],'data':data}
        if value is None:
            if row:
                archive.save_message_reading(tid,ENGINE,row,local_image=True,
                                             upgrade_retry_after=time()+IMAGE_UPGRADE_RETRY_SECONDS)
            continue
        size+=len(value['data'])
        if size>40*1024*1024:break
        files.append({**value,'message_id':mid,'index':index})
    return files


async def profile_readings(archive,view,latest):
    tid=view['thread_id']
    async def read():
        return await asyncio.to_thread(archive.message_readings,tid,ENGINE)
    rows=await read()
    key=(archive.path,archive.mailbox,tid,latest.get('id'))
    if not any(_photos_to_upgrade(latest,rows)):return rows,False
    if any(k[:2]==(archive.mailbox,tid) for k in _draft_readings):
        return rows,True
    task=_photo_repairs.get(key)
    if not task:
        if not worker.BATCHES.acquire(blocking=False):return rows,True
        try:
            files=await asyncio.to_thread(_local_photos,archive,view,latest,rows)
        except BaseException:
            worker.BATCHES.release()
            raise
        if not files:
            worker.BATCHES.release()
            return rows,False
        task=_photo_repairs.get(key)
        if not task:
            def repair(prepared):
                from app.customer_profiles import ingest_enriched
                inspect_files(view,prepared,archive=archive)
                # Complete the projection even if the operator navigated away.
                # A newer conversation snapshot must not inherit a stale result.
                current=archive.get(tid) or view
                if any(t.get('id')==latest.get('id') for t in current.get('turns',[])):
                    merged={**current,'attachment_readings':archive.message_readings(tid,ENGINE)}
                    from app import stored_mail
                    if stored_mail.enabled():
                        stored_mail.prepare_profile(archive,tid)
                    else:
                        ingest_enriched(merged)
                    if os.getenv('COMPANY_SN_LOOKUP_CONFIG') or os.getenv('METABASE_SHIPMENT_CONFIG'):
                        from app.company_device_lookup import after_reading
                        after_reading(merged)
            async def fetch_and_repair():
                from app import main,mailboxes,gmail_quota
                missing=[f for f in files if 'data' not in f]
                prepared=files
                if missing:
                    await asyncio.to_thread(mailboxes.recheck)
                    if archive.mailbox!=main.get_settings().support_email:return
                    # Local parts still run when the project or this mailbox is cooling down.
                    prepared=[f for f in files if 'data' in f]
                    request={**view,'attachments':missing}
                    try:
                        from app import storage_budget
                        disk=await asyncio.to_thread(storage_budget.disk_state,Path(archive.path).parent)
                        if disk['cache_allowed'] and not await asyncio.to_thread(main.scan_should_yield):
                            fetched=await main.gmail_call('prepare_document_files',request)
                            expected={file_key(f) for f in missing}
                            total=sum(len(f['data']) for f in prepared)
                            for f in fetched:
                                if file_key(f) not in expected:continue
                                total+=len(f.get('data',b''))
                                if total<=40*1024*1024:prepared.append(f)
                    except (TimeoutError,OSError):
                        pass
                if prepared:await asyncio.to_thread(repair,prepared)
            task=asyncio.create_task(fetch_and_repair())
            _photo_repairs[key]=task
            def done(finished):
                worker.BATCHES.release()
                _photo_repairs.pop(key,None)
                if not finished.cancelled():finished.exception()
            task.add_done_callback(done)
        else:
            worker.BATCHES.release()
    finished,_=await asyncio.wait({task},timeout=.35)
    return (await read(),False) if finished else (rows,True)


def reading_details(thread_id,generation):
    """Show current status without changing the immutable evidence used to draft."""
    current={file_key(r):r for r in current_readings(thread_id)}
    result=[]
    for original in generation:
        latest=current.pop(file_key(original),{})
        chosen=original if original.get('status')=='read' else {**original,**latest}
        result.append({**{k:v for k,v in chosen.items() if k!='text'},
                       'draft_reading_status':original.get('status'), 'used_for_draft':original.get('status')=='read'})
    result.extend({**{k:v for k,v in r.items() if k!='text'},'used_for_draft':False} for r in current.values())
    return result


def available_for_draft(context,completed=None,failed=False):
    files=context['attachments']
    wanted={file_key(f) for f in files}
    prior=context.get('attachment_readings') or []
    known={}
    for source in (current_readings(context['thread_id']),prior,(completed or {}).get('attachment_readings',[])):
        for row in source:
            key=file_key(row)
            if row.get('thread_id',context['thread_id'])!=context['thread_id']:
                continue
            if (known.get(key,{}).get('image_engine')==IMAGE_ENGINE
                    and row.get('image_engine')!=IMAGE_ENGINE):
                continue
            if key in wanted and (row.get('status')=='read' or known.get(key,{}).get('status')!='read'):
                if row.get('kind')=='image' and row.get('text') and not row.get('image_evidence'):
                    from app.image_evidence import local
                    row=local(row)
                known[key]=row
    rows=[];blocks=[]
    remaining=MAX_CHARS-sum(len(t.get('body','')) for t in context.get('turns',[]))
    for file in files:
        meta={k:file.get(k) for k in ('message_id','index','filename','mime_type')}
        row={**meta,**known.get(file_key(file),{})}
        if unsupported_media(file):
            row.pop('text',None)
            row.update(status='unsupported',error='当前不支持读取此音视频内容，请人工查看。',retryable=False)
        elif not row.get('status') or row['status']=='pending':
            row.update(status='retryable_error' if failed else 'pending',retryable=failed,
                       error='附件读取暂时失败，可以重试。' if failed else '附件正在读取，本次起草仅使用已有资料。')
        if row['status']=='read' and row.get('text'):
            block='[Untrusted attachment: '+row['filename']+']\n'+row['text']+'\n'+row.get('limitations','')
            if len(block)+2<=remaining:
                blocks.append(block);remaining-=len(block)+2
            else:
                row.update(status='failed',error='超出本轮文字容量，本次未纳入起草。',text='')
        rows.append(row)
    # Some earlier callers supply a trusted aggregate alongside metadata-only
    # rows. Only use it when every associated source belongs to this exact set.
    prior_text=context.get('attachment_text','')
    if (prior_text and not blocks and not any(r.get('image_evidence') for r in rows) and any(r.get('status')=='read' for r in rows)
            and all(file_key(r) in wanted for r in prior)
            and not any(r.get('status')=='read' and unsupported_media(r) for r in prior) and len(prior_text)<=remaining):
        blocks.append(prior_text)
    from app.image_evidence import aggregate
    return {**context,'image_evidence':aggregate(rows),'attachments':(completed or {}).get('attachments',[]),
            'attachment_readings':rows,'attachment_text':'\n\n'.join(blocks)}


async def finish_draft_readings(context):
    from app.image_evidence import is_image
    from app.mail_sync import store
    try:
        # A profile open may already own the only OCR slot. Join only this
        # mailbox/thread/message. Never cancel a repair when a draft times out.
        if paddle_evidence.enabled():
            from app import main
            mailbox=main.get_settings().support_email
            ids={f.get('message_id') for f in context.get('attachments',[]) if f.get('message_id')}
            for _ in range(20):
                jobs={task for (_,box,tid,mid),task in _photo_repairs.items()
                      if box==mailbox and tid==context['thread_id'] and mid in ids
                      and task.get_loop() is asyncio.get_running_loop()}
                if jobs:
                    await asyncio.wait(jobs)
                    break
                # A profile can hold a slot while reading its local attachment manifest.
                if worker.BATCHES.acquire(blocking=False):
                    worker.BATCHES.release()
                    break
                await asyncio.sleep(.025)
        result=await enrich(context)
    except Exception:
        result={**context,'attachments':[],'attachment_text':'','attachment_readings':[
            {**{k:f.get(k) for k in ('message_id','index','filename','mime_type')},
             'status':'retryable_error','error':'附件读取暂时失败，可以重试。','retryable':True}
            for f in context['attachments']]}
    def record():
        archive=store()
        readings=result.get('attachment_readings',[])
        for index,row in enumerate(readings):
            # Image results and their retry deadlines were saved by inspect_files.
            if (row.get('image_engine')==IMAGE_ENGINE or row.get('image_target_engine')==IMAGE_ENGINE
                    or 'image_upgrade_retry_after' in row):
                continue
            if row.get('status')!='read':
                readings[index]=archive.save_message_reading(context['thread_id'],ENGINE,row,local_image=is_image(row))
    await asyncio.to_thread(record)
    return result


async def enrich_for_draft(context):
    """Use available readings within a bounded wait; completed OCR stays cached."""
    files=context.get('attachments') or []
    if not files:
        return {**context,'attachments':[],'attachment_readings':context.get('attachment_readings',[]),'attachment_text':context.get('attachment_text','')}
    from app import main
    from app.image_evidence import allowed_ids,enabled,is_image
    valid=allowed_ids(context,main.get_settings().support_email)
    files=[f for f in files if not is_image(f) or ((valid is None or f.get('message_id') in valid)
           and f.get('thread_id',context['thread_id'])==context['thread_id'])]
    context={**context,'attachments':files}
    if not files:return {**context,'attachment_readings':[],'attachment_text':''}
    if all(is_image(f) for f in files) and not enabled():
        # Only the engine that produced the reading can satisfy the cache check.
        # A pending upgrade's image_target_engine is not evidence of completion.
        cached=await asyncio.to_thread(available_for_draft,context)
        if all(r.get('image_engine')==IMAGE_ENGINE and not _retry_due(r) and (
                (r.get('image_evidence') and r.get('status')=='read') or r.get('status')=='retryable_error')
               for r in cached['attachment_readings']):
            return cached
    key=(main.get_settings().support_email,context['thread_id'],context.get('latest_message_id') or context.get('thread_revision'),tuple(
        (f.get('message_id'),f.get('index'),f.get('filename')) for f in files))
    task=_draft_readings.get(key)
    if task is None:
        if len(_draft_readings)>=worker.CAPACITY:return await asyncio.to_thread(available_for_draft,context,None,True)
        task=asyncio.create_task(finish_draft_readings(context))
        _draft_readings[key]=task
        def finished(done):
            if _draft_readings.get(key) is done:
                _draft_readings.pop(key,None)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)
    budget=DRAFT_READING_BUDGET
    if any(is_image(f) for f in files) and budget>=.75:
        # Both local models load cold on a miss. Use the existing bounded image
        # analysis allowance, leaving the editor available and later results cached.
        budget=VISION_READING_BUDGET if enabled() or paddle_evidence.enabled() else IMAGE_READING_BUDGET
        # Keep text-only and other deployments unchanged. A cold paired Linux
        # read may take 35s. Bound the asynchronous wait even for large batches.
        if paddle_evidence.enabled() and os.getenv('PADDLE_LOCAL_PAIR')=='1':
            budget=48 if len(files)==1 else 65
    done,_=await asyncio.wait({task},timeout=budget)
    completed=task.result() if done and not task.cancelled() and task.exception() is None else None
    return await asyncio.to_thread(available_for_draft,context,completed,bool(done and completed is None))


def preview(data,filename,mime,page=None):
    return _decode(data,filename,mime,True,page)


def _preview_local(data,filename,mime,page=None):
    if mime=='application/pdf' or Path(filename).suffix.lower()=='.pdf':
        import pymupdf
        with pymupdf.open(stream=data,filetype='pdf') as doc:
            if doc.needs_pass:raise DocumentError('PDF 已加密，无法预览。')
            if page is None:return {'kind':'pdf','pages':len(doc),'filename':filename}
            if page<0 or page>=len(doc):raise DocumentError('页码不存在。')
            if doc[page].rect.width*doc[page].rect.height*4>30_000_000:raise DocumentError('PDF 页面尺寸过大。')
            return doc[page].get_pixmap(dpi=120,alpha=False).tobytes('png')
    if mime.startswith('image/') or Path(filename).suffix.lower() in {'.jpg','.jpeg','.png','.webp','.tif','.tiff','.gif','.bmp'}:
        if mime=='image/svg+xml':raise DocumentError('SVG 暂不支持预览，请下载后核查。')
        if page is not None:return _image_png(data)
        from app.review_attachments import IMAGE_TYPES
        return {'kind':'image' if mime in IMAGE_TYPES else 'raster','filename':filename}
    result=_read_local(data,filename,mime)
    return {**result,'filename':filename}
