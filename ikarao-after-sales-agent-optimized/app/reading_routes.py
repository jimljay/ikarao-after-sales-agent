"""Authenticated customer-message reading over the Gmail mirror."""
import os
from typing import Annotated, Literal

import asyncio
from fastapi import APIRouter, Depends, HTTPException, Path, Request

from app import chinese_reading as reading, history_tiers, mail_sync, mailboxes, stored_mail
from app.review_routes import access, services

router = APIRouter(prefix='/review', dependencies=[Depends(access)])
Id = Annotated[str, Path(min_length=1, max_length=128)]


@router.get('/threads/{thread_id}/messages/{message_id}/chinese-reading')
@router.post('/threads/{thread_id}/messages/{message_id}/chinese-reading')
async def chinese_reading(request: Request, thread_id: Id, message_id: Id,
                          mode: Literal['summary', 'translation'] = 'summary'):
    if request.state.actor['id'] == 'operator':
        raise HTTPException(403, '请以有权查看此邮箱的工作台账号登录。')
    archive = await asyncio.to_thread(mail_sync.store)
    view = await asyncio.to_thread(archive.get, thread_id, include_state=True)
    entry = reading.source(view, archive.mailbox, thread_id, message_id)
    if not entry:
        raise HTTPException(404, '当前邮箱没有所选客户来信。')
    binding = mailboxes.current.get()
    status = {'status':'unavailable'}
    if reading.enabled():
        status = await asyncio.to_thread(reading.lookup, archive, entry, mode)
        if not entry.text or len(entry.text) > reading.MAX_BODY:
            status = {'status':'empty'}
        elif status['status'] not in ('ready','empty') and not reading.configured(services().get_settings()):
            status = {'status':'unavailable'}
        elif request.method == 'POST' and (mode == 'translation' or not stored_mail.enabled()):
            await asyncio.to_thread(mailboxes.recheck)
            status = await asyncio.to_thread(reading.schedule, archive, entry, mode)
    # Do not return data if the browser's mailbox authorization changed while reading.
    await asyncio.to_thread(mailboxes.recheck)
    return {'mailbox_id':binding.box['id'] if binding else 'default', 'thread_id':thread_id,
            'message_id':message_id, 'mode':mode, 'source_revision':entry.revision,
            'precomputed_only':mode=='summary' and stored_mail.enabled(), **status}


def thread_metadata(entry):
    return dict(source_revision=entry.revision, turn_count=entry.turn_count,
                customer_turns=entry.customer_turns, support_turns=entry.support_turns,
                truncated=entry.truncated)


@router.get('/threads/{thread_id}/thread-summary')
@router.post('/threads/{thread_id}/thread-summary')
async def thread_summary(request: Request, thread_id: Id):
    if request.state.actor['id'] == 'operator':
        raise HTTPException(403, '请以有权查看此邮箱的工作台账号登录。')
    if request.method == 'GET':
        archive = history_tiers.local_archive()
        if not await asyncio.to_thread(os.path.isfile, archive.path):
            raise HTTPException(404, '当前邮箱没有可摘要的客户来信。')
    else:
        archive = await asyncio.to_thread(mail_sync.store)
    entry = await asyncio.to_thread(reading.archive_thread_source, archive, thread_id)
    if not entry:
        raise HTTPException(404, '当前邮箱没有可摘要的客户来信。')
    binding = mailboxes.current.get()
    status = {'status':'unavailable'}
    if reading.enabled():
        if request.method == 'POST' and reading.configured(services().get_settings()):
            await asyncio.to_thread(mailboxes.recheck)
            status = await asyncio.to_thread(reading.schedule_thread, archive, entry)
        else:
            status = await asyncio.to_thread(reading.lookup_thread, archive, entry)
            if request.method == 'POST' and status['status'] != 'ready':
                status = {'status':'unavailable'}
    await asyncio.to_thread(mailboxes.recheck)
    return {'mailbox_id':binding.box['id'] if binding else 'default', 'thread_id':thread_id,
            'mode':reading.THREAD_MODE, **thread_metadata(entry), **status}


async def decorate(archive, view, *, actor=None):
    if (actor.get('id') if isinstance(actor, dict) else actor) == 'operator':
        return {**view, 'thread_reading':{'eligible':False}}
    if not reading.enabled():
        return view
    thread = view.get('thread_id')
    result = {**view, 'thread_reading':{'eligible':False}}
    if not thread or not view.get('turns'):
        return result
    try:
        entry = await asyncio.to_thread(reading.archive_thread_source, archive, thread, view)
        if entry:
            info = {'eligible':True, **thread_metadata(entry), 'status':'failed'}
            result['thread_reading'] = info
            info.update(await asyncio.to_thread(reading.lookup_thread, archive, entry))
        return await asyncio.to_thread(_legacy_labels, archive, result, thread)
    except Exception:
        # Optional assistance must not take down the original message view.
        from app.stability import alert
        alert('chinese_reading_cache_failed')
        return result


def _legacy_labels(archive, view, thread):
    entries = {} if view.get('reply_state') == 'notice' else {
        entry.message: entry for turn in view['turns']
        if (entry := reading.turn_source(turn, archive.mailbox, thread))
    }
    labels = reading.labels(archive, thread, entries)
    def put(turn):
        entry = entries.get(turn.get('id'))
        if not entry:
            return {**turn, 'chinese_reading_eligible':False}
        label = labels.get(entry.message)
        return {**turn, 'chinese_reading_eligible':True, 'chinese_reading_source_revision':entry.revision,
                **({'intent_label_zh':label} if label else {})}
    result = {**view, 'turns':[put(turn) for turn in view['turns']]}
    if result.get('selected_message'):
        result['selected_message'] = put(result['selected_message'])
    return result
