"""Authenticated product knowledge administration; all original files private."""
import asyncio
import re
from fastapi import APIRouter,Depends,HTTPException,Query,Request
from fastapi.responses import FileResponse
from pydantic import BaseModel,Field
from app import review_routes as review
from app.product_knowledge import store,KnowledgeError,MAX_BYTES,retrieve

router=APIRouter(prefix='/review/product-knowledge',dependencies=[Depends(review.access)],tags=['产品知识库'])
tasks=set()


def checked(call,*args):
    try:return call(*args)
    except KnowledgeError as exc:raise HTTPException(409,detail=str(exc)) from None


@router.get('/sources',dependencies=[Depends(review.administrator)])
async def sources():return {'sources':await asyncio.to_thread(store().sources)}


@router.post('/upload',dependencies=[Depends(review.administrator)])
async def upload(request:Request,filename:str=Query(min_length=1,max_length=180),product:str=Query(default='',max_length=160)):
    data=bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data)>MAX_BYTES:raise HTTPException(413,detail='资料每份最多 20 MB。')
    if not data:raise HTTPException(422,detail='文件为空。')
    try:result=await asyncio.to_thread(store().import_source,bytes(data),filename,request.state.actor['username'],product)
    except KnowledgeError as exc:raise HTTPException(422,detail=str(exc)) from None
    except Exception:raise HTTPException(422,detail='资料读取失败，请检查文件格式、加密或损坏情况。') from None
    return result


class Activate(BaseModel):
    revision:int=Field(ge=1)
    enabled:bool


@router.put('/sources/{source_id}/active',dependencies=[Depends(review.administrator)])
async def activate(source_id:str,payload:Activate,request:Request):
    return checked(store().activate,source_id,payload.revision,payload.enabled,request.state.actor['username'])


@router.get('/sources/{source_id}/facts',dependencies=[Depends(review.administrator)])
async def facts(source_id:str,offset:int=Query(default=0,ge=0),q:str=Query(default='',max_length=200)):
    return await asyncio.to_thread(checked,store().facts,source_id,offset,q)


class FactEdit(BaseModel):
    revision:int=Field(ge=1)
    value:str=Field(max_length=4000)
    status:str=Field(pattern='^(ready|unknown|review)$')


@router.put('/sources/{source_id}/facts/{fact_id}',dependencies=[Depends(review.administrator)])
async def edit_fact(source_id:str,fact_id:str,payload:FactEdit,request:Request):
    return checked(store().edit_fact,source_id,fact_id,payload.revision,payload.value,payload.status,request.state.actor['username'])


@router.get('/sources/{source_id}/file')
async def original_file(source_id:str):
    s=store();record=s.source(source_id)
    if not record or not (s.folder/source_id).is_file():raise HTTPException(404,detail='资料原文件不存在。')
    return FileResponse(s.folder/source_id,filename=record['filename'],media_type='application/octet-stream',headers={
        'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'; sandbox"})


@router.get('/search')
async def search(q:str=Query(min_length=1,max_length=8000)):
    return await asyncio.to_thread(retrieve,{'subject':'','turns':[{'body':q,'role':'customer'}]})
