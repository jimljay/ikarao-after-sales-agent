"""Write a snapshot of the authorized mailbox to a transient, bounded-memory text or Excel file."""
from dataclasses import dataclass
import hashlib
from datetime import datetime, timezone, timedelta
from email.utils import getaddresses
from itertools import groupby
import json
import os
from pathlib import Path
from contextlib import contextmanager
from collections import OrderedDict
import threading
import re
import tempfile
import zlib

from fastapi import HTTPException
from fastapi.responses import FileResponse
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from app.email_parser import (extract_email_address, form_recipient, is_website_support_form,
                              parse_website_form_submission, should_skip_message)

COLUMNS=('北京时间','方向','发件人','收件人','抄送','密送','主题','正文','线程 ID','消息 ID','关联客户来信 ID','正文分段','原邮件日期','资料状态')
EXPORT_MEDIA = {'txt': 'text/plain; charset=utf-8',
                'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
ROW_LIMIT=1048576
LOCAL=timezone(timedelta(hours=8))
ILLEGAL=re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


@dataclass(frozen=True)
class MessageSelection:
    kind: str = 'all'
    ids: frozenset[str] = frozenset()

    def accepts(self, mid):
        return (mid in self.ids) if self.kind == 'explicit' else (mid not in self.ids)


ALL_MESSAGES = MessageSelection()
STALE_SELECTION = '历史邮件镜像已更新，请刷新选择列表并重新核对数量。'


def snapshot_version(archive, db, state, query, scope, expected=None):
    thread_stamp = db.execute(
        'SELECT COUNT(*), MAX(updated) FROM mail_threads WHERE mailbox=?', (archive.mailbox,)
    ).fetchone()
    dispositions = db.execute(
        'SELECT MAX(updated_at) FROM mail_dispositions WHERE mailbox=?', (archive.mailbox,)
    ).fetchone()[0]
    stamp = [archive.mailbox, state, query, scope, *thread_stamp, dispositions]
    token = hashlib.sha256(json.dumps(stamp, ensure_ascii=False).encode()).hexdigest()
    if expected is not None and token != expected:
        raise HTTPException(409, detail=STALE_SELECTION)
    return token


def excel_text(value):
    # Excel/XML cannot encode these characters; make their position explicit.
    return ILLEGAL.sub(lambda m:'\\u%04x'%ord(m.group()),str(value or ''))


class MessageSheet:
    def __init__(self,book):
        self.book=book
        self.sheet=None
        self.count=0
        self.pages=0
        self.next_sheet()

    def next_sheet(self):
        self.pages+=1
        self.sheet=self.book.create_sheet('邮件'+str(self.pages))
        self.sheet.freeze_panes='A2'
        self.sheet.append(COLUMNS)
        self.count=1

    def write(self,values):
        # One supplementary Unicode character consumes two UTF-16 units in Excel.
        # Split every long field on character boundaries, including address lists.
        values=[excel_text(v) for v in values]
        chunks=max(1,max((len(v)+15999)//16000 for v in values))
        for part in range(chunks):
            if self.count>=ROW_LIMIT:self.next_sheet()
            row=[]
            for i,value in enumerate(values):
                segment=value[part*16000:(part+1)*16000] if i==7 or len(value)>16000 else value
                cell=WriteOnlyCell(self.sheet,value=f'{part+1}/{chunks}' if i==11 else segment)
                cell.data_type='s'  # Customer-controlled text must never become an Excel formula.
                row.append(cell)
            self.sheet.append(row)
            self.count+=1


def snapshot_rows(archive,db,state,q,scope,*,keys=False):
    select='SELECT t.id,t.updated,' if keys else 'SELECT t.id,t.snapshot,r.value,'
    join=' FROM mail_threads t '
    if not keys:join+='LEFT JOIN mail_raw r ON r.mailbox=t.mailbox AND r.id=t.id '
    if state=='no_reply':
        # Preserve marked old/cold messages even if the thread mirror no longer exists.
        from app.mail_disposition import list_filter
        where,args=list_filter(archive.mailbox,q,scope)
        columns='d.thread_id,coalesce(t.updated,d.updated_at),' if keys else 'd.thread_id,t.snapshot,r.value,'
        raw_join='' if keys else ' LEFT JOIN mail_raw r ON r.mailbox=d.mailbox AND r.id=d.thread_id '
        return db.execute('SELECT '+columns+'d.message_id FROM mail_dispositions d LEFT JOIN mail_threads t '
            'ON t.mailbox=d.mailbox AND t.id=d.thread_id '+raw_join+
            'WHERE '+where+' ORDER BY d.thread_id,d.message_id',args)
    where,args=archive.list_filter(state,q,scope)
    return db.execute(select+'NULL'+join+'WHERE '+where+' ORDER BY t.latest_ms DESC,t.id',args)


def messages(view,raw,mailbox):
    inbound={}
    last=None
    turns = view.get('turns', [])
    def timestamp(turn):
        return int(turn.get('received_ms') or raw.get(turn.get('id'), {}).get('internalDate') or 0)
    if all(timestamp(turn) for turn in turns):
        turns = sorted(turns, key=timestamp)
    for turn in turns:
        mid=turn.get('id')
        if not mid:continue
        message=raw.get(mid,{})
        labels=set(message.get('labelIds',[]))
        if labels & {'DRAFT','SPAM','TRASH'}:continue
        h={k['name'].lower():k['value'] for k in message.get('payload',{}).get('headers',[])}
        sender=h.get('from',turn.get('sender',''))
        h.setdefault('from',sender)
        h.setdefault('subject',turn.get('subject',view.get('subject','')))
        body=turn.get('body','')
        parent=''
        buyer=''
        if 'SENT' in labels:
            direction='已发送'
            auto=h.get('auto-submitted','no').lower() not in ('','no') or h.get('precedence','').lower() in ('bulk','list','junk')
            recipients={a.lower() for _,a in getaddresses([v for v in (h.get('to',''),h.get('cc','')) if v.strip()]) if a}
            refs=(h.get('in-reply-to') or h.get('references','')).split()
            if not auto:
                if refs and refs[-1] in inbound:
                    candidate,owner=inbound[refs[-1]]
                    if owner in recipients:parent=candidate
                elif not refs and len(recipients)==1:
                    owner=next(iter(recipients))
                    subject=re.sub(r'^(?:re:\s*)+','',h['subject'].strip(),flags=re.I).casefold()
                    if last and last[1:]==(owner,subject):
                        parent=last[0]
                if parent and h.get('message-id'):
                    inbound[h['message-id'].strip()]=(parent,owner)
        elif turn.get('is_support'):
            direction='发件身份待核实'
        else:
            skipped=should_skip_message(h,mailbox)[0] or turn.get('profile_eligible') is False
            buyer='' if skipped else extract_email_address(sender)
            if not skipped and is_website_support_form(h):
                buyer=form_recipient(h,parse_website_form_submission(body),mailbox)
            direction='客户来信' if buyer else '其他收件'
            if buyer:
                if h.get('message-id'):inbound[h['message-id'].strip()]=(mid,buyer)
        subject=re.sub(r'^(?:re:\s*)+','',h['subject'].strip(),flags=re.I).casefold()
        if buyer:last=(mid,buyer,subject)
        elif parent:last=(parent,owner,subject)
        else:last=None
        ms=turn.get('received_ms') or message.get('internalDate')
        date=datetime.fromtimestamp(int(ms)/1000,LOCAL).strftime('%Y-%m-%d %H:%M:%S') if ms else ''
        status=[]
        if not message:status.append('缺原始邮件元数据')
        if turn.get('truncated'):status.append('镜像正文已截断')
        if not body:status.append('无可导出的文字正文')
        stack=[message.get('payload',{})]
        while stack:
            part=stack.pop()
            if (part.get('mimeType') in ('text/plain','text/html') and not part.get('filename')
                    and part.get('body',{}).get('attachmentId') and not part['body'].get('data')):
                status.append('外置正文片段未保存在镜像');break
            stack.extend(part.get('parts',[]))
        yield [date,direction,sender,h.get('to',turn.get('to','')),h.get('cc',''),h.get('bcc',''),h['subject'],body,
               view['thread_id'],mid,parent,'',h.get('date',turn.get('date','')),'；'.join(status),int(ms or 0)]


def decode_rows(archive,tid,snapshot,raw):
    if not snapshot:return []
    view=json.loads(zlib.decompress(snapshot))
    view['thread_id']=tid
    originals={m['id']:m for m in json.loads(zlib.decompress(raw)).get('messages',[])} if raw else {}
    return list(messages(view,originals,archive.mailbox))


def selected_rows(rows,selected,mode,tid):
    if mode=='conversations':
        replies={r[9]:r[10] for r in rows if r[10]}
        included=set(replies)|set(replies.values())
        return [r for r in rows if r[9] in included and (not selected or r[9]==selected)]
    if not selected:return rows
    return [r for r in rows if r[9]==selected] or [
        ['','来信（处置记录）','','','','','','',tid,selected,'','','','标记仍在，镜像缺消息正文及元数据',0]]


# Counts, selection pages and small exports share mailbox-scoped membership only.
# Keep message bodies and MIME out of the index.
_index_lock = threading.Lock()
_message_ids = OrderedDict()


def thread_rows(archive, db, tid):
    source = db.execute(
        """SELECT t.snapshot,r.value FROM mail_threads t LEFT JOIN mail_raw r
           ON r.mailbox=t.mailbox AND r.id=t.id WHERE t.mailbox=? AND t.id=?""",
        (archive.mailbox, tid),
    ).fetchone()
    return decode_rows(archive, tid, *source) if source else []


def eligible_ids(archive, db, tid, updated, marked, mode):
    key = (archive.path, archive.mailbox, tid, updated, marked)
    with _index_lock:
        cached = _message_ids.get(key)
        if cached is not None:
            _message_ids.move_to_end(key)
            return cached[mode]
    rows = thread_rows(archive, db, tid)
    ids = {kind: tuple(dict.fromkeys(r[9] for r in selected_rows(rows, marked, kind, tid)))
           for kind in ('messages', 'conversations')}
    with _index_lock:
        _message_ids[key] = ids
        if len(_message_ids) > 60000:
            _message_ids.popitem(last=False)
    return ids[mode]


def matching_groups(archive, db, state, q, scope, mode, selection):
    seen = set()
    if selection.kind == 'explicit' and not selection.ids:
        return
    for tid, updated, marked in snapshot_rows(archive, db, state, q, scope, keys=True):
        ids = eligible_ids(archive, db, tid, updated, marked, mode)
        new_ids = [mid for mid in ids if mid not in seen and selection.accepts(mid)]
        if new_ids:
            seen.update(new_ids)
            yield tid, marked, new_ids
            if selection.kind == 'explicit' and len(seen) == len(selection.ids):
                return


def export_groups(archive, db, state, q, scope, mode, selection):
    if selection.kind == 'explicit':
        for tid, marked, ids in matching_groups(archive, db, state, q, scope, mode, selection):
            rows = selected_rows(thread_rows(archive, db, tid), marked, mode, tid)
            yield tid, rows, set(ids)
    else:
        for tid, view_blob, raw, marked in snapshot_rows(archive, db, state, q, scope):
            rows = selected_rows(decode_rows(archive, tid, view_blob, raw), marked, mode, tid)
            yield tid, rows, {r[9] for r in rows if selection.accepts(r[9])}


@contextmanager
def private_workbook():
    book=Workbook(write_only=True)
    try:
        yield book
    finally:
        # openpyxl removes these private XML spool files on successful save.
        # Also remove them on a corrupt mirror, full disk or cancelled build.
        for sheet in book.worksheets:
            writer=sheet._writer
            if writer and Path(writer.out).exists():
                try:
                    if not sheet.closed:sheet.close()
                finally:
                    writer.cleanup()


def export_rows(archive, state, q, scope, mode, selection, snapshot):
    seen = set()
    with archive.connection() as db:
        db.execute('BEGIN')
        snapshot_version(archive, db, state, q, scope, snapshot)
        for _, rows, included in export_groups(archive, db, state, q, scope, mode, selection):
            for row in rows:
                mid = row[9]
                if mid in seen or mid not in included:
                    continue
                seen.add(mid)
                if row[10] not in included:
                    row[10] = ''
                yield row


def write_text(path, rows, mode):
    threads = messages_written = 0
    with open(path, 'w', encoding='utf-8', errors='backslashreplace', newline='') as out:
        for tid, group in groupby(rows, key=lambda row: row[8]):
            threads += 1
            if mode == 'conversations':
                out.write(f'【对话】 {tid}\n')
                # Sort only the selected messages of this conversation. The final
                # internal column carries Gmail's millisecond timestamp, when known.
                group = sorted(group, key=lambda row: (not row[-1], row[-1]))
            for row in group:
                date = row[0] + '（北京时间）' if row[0] else row[12]
                out.write('────────────────────────────────\n')
                for label, value in [('日期', date), ('方向', row[1]), ('发件人', row[2]),
                                     ('收件人', row[3]), ('抄送', row[4]), ('密送', row[5]),
                                     ('主题', row[6]), ('线程 ID', tid), ('消息 ID', row[9]),
                                     ('资料状态', row[13])]:
                    if value or label in ('日期','方向','发件人','收件人','主题'):
                        out.write(f'{label}：{value or ""}\n')
                out.write('\n')
                out.write(row[7] or '')
                out.write('\n\n')
                messages_written += 1
        if not messages_written:
            out.write('当前导出范围内没有邮件。\n')
    return threads, messages_written


def write_export(archive,path,state,q,scope,mode,selection=ALL_MESSAGES,snapshot=None,*,file_format='xlsx'):
    rows = export_rows(archive, state, q, scope, mode, selection, snapshot)
    if file_format == 'txt':
        return write_text(path, rows, mode)
    with private_workbook() as book:
        summary=book.create_sheet('导出说明')
        sheet=MessageSheet(book)
        thread_count=message_count=0
        for _, group in groupby(rows, key=lambda row: row[8]):
            thread_count += 1
            for row in group:
                sheet.write(row[:len(COLUMNS)])
                message_count += 1
        for label,val in [('范围','当前授权邮箱的服务器镜像，按线程搜索。旧邮件按镜像已存范围导出。'),
                          ('筛选',state),('搜索词',q),('消息选择','指定消息' if selection.kind=='explicit' else '完整筛选（扣除排除项）'),('时间范围',scope),('模式',mode),
                          ('线程数',str(thread_count)),('消息数',str(message_count)),
                          ('附件','工作簿只导出文字正文。附件文件不包含在工作簿内。'),
                          ('已发送依据','Gmail SENT 标签。对话模式还要求同线程此前客户和收件人对应；有回复引用时须匹配来信。'),
                          ('长文本','超过单元格容量按分段顺序续写。非法 XML 控制字符用反斜线 u 加码位表示。')]:
            cell=WriteOnlyCell(summary,value=excel_text(val));cell.data_type='s';summary.append([label,cell])
        book.save(path)
        return thread_count,message_count


class Download(FileResponse):
    async def __call__(self,scope,receive,send):
        try:await super().__call__(scope,receive,send)
        finally:Path(self.path).unlink(missing_ok=True)


def export_response(archive,state,q,scope,mode,selection=ALL_MESSAGES,snapshot=None,*,file_format='xlsx'):
    fd,path=tempfile.mkstemp(prefix='ikarao-mail-',suffix='.'+file_format);os.close(fd)
    try:
        threads,count=write_export(archive,path,state,q,scope,mode,selection,snapshot,file_format=file_format)
        return Download(path,filename=f'ikarao-{mode}.{file_format}',media_type=EXPORT_MEDIA[file_format],
                        headers={'Cache-Control':'no-store','X-Export-Messages':str(count),'X-Export-Threads':str(threads)})
    except BaseException:
        Path(path).unlink(missing_ok=True)
        raise
