"""Member-only calls and native transcripts; no customer data or live Zoom traffic."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException
import httpx
from app import zoom_personal_media as m
from app import zoom_user_history as h
from app.operations import OperationsStore

CLIENT = httpx.Client

class PersonalMedia(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'member'
        self.s=OperationsStore('sqlite',str(Path(tmp.name)/'operations.db'))
        self.target=('example','user','u802')
        self.now=100000
        self.row=dict(key='zoom_history_test',call_id='c1',call_element_id='e1',recording_id='r1',date_time='date',caller_number='',result='已接',metadata_only=True,member_automatic=True)
        self.record=dict(key='saved',kind='zoom_recording',account_id='example',owner_id='u802',owner_type='user',recording_id='r1',restricted=True)
        self.s._atomic(h.key(self.target),lambda _:(dict(rows=[self.row],synced_at=self.now),None))
        self.s._atomic('saved',lambda _:(self.record,None))
        for ctx in (patch.object(m,'GRANT',self.path),patch('app.zoom_phone.channel_target',return_value=self.target),patch('app.main.base_operations',return_value=self.s),patch.dict(os.environ,ZOOM_PHONE_REVIEWER_IDS='staff'),patch('app.zoom_personal_media.time.time',return_value=self.now)):
            ctx.start();self.addCleanup(ctx.stop)
        self.actor={'id':'staff','role':'staff'}
        self.scopes=' '.join([m.HISTORY,m.AUDIO,m.TEXT])
        self.allow()
    def allow(self):
        m.set_session(self.target,'fixture-member',self.scopes,self.now+999,self.now)
    def detail(self,owner=None,**changes):
        data=dict(id='r1',call_id='c1',call_element_id='e1',direction='inbound',recording_type='Automatic',
            owner=dict(type='user',id='u802',extension_number=802,**(owner or {})),download_url='https://zoom.us/v2/phone/recording/download/a1')
        return dict(data,**changes)
    def client(self,detail,status=200):
        def send(request):
            self.assertEqual(request.url.path,'/v2/phone/call_element/e1/recording')
            self.assertEqual(request.headers['authorization'],'Bearer fixture-member')
            return httpx.Response(status,json=detail)
        return CLIENT(transport=httpx.MockTransport(send))
    def test_field_missing_is_only_an_opportunity_for_live_personal_access(self):
        with self.client(self.detail()) as c:m.review_details(c,self.s,self.target,m.session(self.target,self.now),self.now)
        items=h.merge(self.s.get(h.key(self.target)),[self.record],(),self.now)
        m.annotate(items,self.s.get(h.key(self.target)),self.s,self.target,self.now)
        self.assertTrue(items[0]['personal_media'])
        self.assertTrue(self.s.get('saved')['restricted'])
        with patch.object(m.httpx,'Client',return_value=self.client(self.detail())),patch.object(m.media,'get_media',side_effect=HTTPException(403)) as gm:
            with self.assertRaises(HTTPException) as exc:m.read(self.row['key'],self.actor,'transcript',None)
            self.assertEqual(exc.exception.status_code,403)
            gm.assert_called_once_with({'transcript_file':'r1'},'transcript',None,member_token='fixture-member')
    def test_owner_identity_policy_and_distinct_failures(self):
        for detail,status,expected in [(self.detail({'has_access_permission':False}),200,'restricted'),(self.detail(soft_deleted=True),200,'restricted'),
            (self.detail(direction='outbound'),200,'unknown'),(self.detail(id='another'),200,'unknown'),(self.detail(call_element_id='other'),200,'unknown'),
            ({**self.detail(),'owner':dict(type='user',id='other',extension_number=803)},200,'unknown'),({},403,'restricted'),({},404,'not_found'),({},429,'unavailable')]:
            with self.subTest(status=status,expected=expected), self.client(detail,status) as c:
                self.assertEqual(m.check_detail(c,'fixture-member',self.row,self.target,'r1')['state'],expected)
    def test_expired_wrong_owner_admin_scope_and_no_transcript_grant(self):
        self.assertIsNone(m.session(self.target,self.now+241));self.assertIsNone(m.session(('account','user','other'),self.now))
        for scope in (m.HISTORY,m.HISTORY+' '+m.AUDIO+':admin'):
            m.set_session(self.target,'fixture-member',scope,self.now+999,self.now)
            self.assertFalse(self.path.exists())
        m.set_session(self.target,'fixture-member',m.HISTORY+' '+m.AUDIO,self.now+999,self.now)
        with patch.object(m.media,'get_media') as gm:
            for actor in (self.actor,{'id':'other','role':'admin'}):
                with self.assertRaises(HTTPException) as e:m.read(self.row['key'],actor,'transcript',None)
                self.assertEqual(e.exception.status_code,403)
            gm.assert_not_called()
    def test_audio_and_text_read_independently_and_only_on_bound_row(self):
        with patch.object(m.httpx,'Client',side_effect=lambda **k:self.client(self.detail())),patch.object(m.media,'get_media',side_effect=['audio',{'text':'fixture'}]) as gm:
            self.assertEqual(m.read(self.row['key'],self.actor,'audio','bytes=0-7'),'audio')
            self.assertEqual(m.read(self.row['key'],self.actor,'transcript',None),{'text':'fixture'})
            self.assertEqual(gm.call_args_list[0].kwargs,{'member_token':'fixture-member'})
            with self.assertRaises(HTTPException):m.read('other_history',self.actor,'audio',None)
            self.assertEqual(gm.call_count,2)
    def test_no_recording_and_duplicate_call_do_not_fabricate_media(self):
        row={**self.row,'recording_id':''}
        self.assertEqual(list(m.bindings([row],[])),[])
        self.assertEqual(list(m.bindings([row,row],[dict(recording_id='r1',call_id='c1')])),[])
        self.assertEqual(list(m.bindings([row],[dict(recording_id='r1',call_id='c1'),dict(recording_id='r2',call_id='c1')])),[])

    def test_history_review_budget_then_no_duplicate_checks_for_35_calls(self):
        rows=[dict(self.row,key='h'+str(i),call_id='c'+str(i),call_element_id='e'+str(i),
                   recording_id=('r'+str(i) if i<13 else '')) for i in range(35)]
        history=dict(rows=rows,synced_at=self.now)
        self.s._atomic(h.key(self.target),lambda _:(history,None))
        queried=[]
        def per_call(_client,access,row,owner,rid):
            self.assertEqual((access,owner),('fixture-member',self.target))
            queried.append(rid)
            return {'state':'check_on_open','audio':rid,'transcript':rid}
        grant=m.session(self.target,self.now)
        with patch.object(m,'check_detail',side_effect=per_call):
            for i,n in enumerate((6,12,13,13)):
                m.review_details(None,self.s,self.target,grant,self.now+i*120)
                self.assertEqual(len(queried),n)
        self.assertEqual(len(set(queried)),13)
        self.assertEqual(len(self.s.get(h.key(self.target)+':media')['rows']),13)

    def test_media_transport_receives_only_the_member_and_distinguishes_transcript_denial(self):
        called=[]
        def world(req):
            called.append((req.url.path,req.headers.get('authorization')))
            if '/recording_transcript/' in req.url.path:
                return httpx.Response(403)
            return httpx.Response(206,content=b'ID3fixture',headers={'content-type':'audio/mpeg'})
        with patch('app.zoom_phone_media.httpx.HTTPTransport',side_effect=lambda **kw:httpx.MockTransport(world)),patch.object(m.media,'token',side_effect=AssertionError('unexpected admin credential')):
            audio=m.media.get_media({'audio_file':'r1'},'audio','bytes=0-7',member_token='fixture-member')
            self.assertEqual(audio.status_code,206)
            import asyncio
            asyncio.run(audio.background())
            with self.assertRaises(HTTPException) as fail:
                m.media.get_media({'transcript_file':'r1'},'transcript',member_token='fixture-member')
            self.assertEqual(fail.exception.status_code,403)
        self.assertEqual(called,[('/v2/phone/recording/download/r1','Bearer fixture-member'),
                                 ('/v2/phone/recording_transcript/download/r1','Bearer fixture-member')])

    def test_each_medium_uses_its_own_grant_and_content_result(self):
        from app.zoom_phone import recording_key
        key=recording_key(self.target,'r1')
        local={**self.record,'key':key,'member_binding':dict(rid='r1',call='c1',element='e1',audio='a1')}
        self.s._atomic(key,lambda _:(local,None))
        for scopes,audio_status,text_status in [
            (self.scopes,206,403),(self.scopes,403,200),(m.HISTORY+' '+m.TEXT,403,200)
        ]:
            with self.subTest(scopes=scopes,audio=audio_status):
                m.set_session(self.target,'fixture-member',scopes,self.now+300,self.now)
                calls=[]
                def content(record,kind,byte_range,*,member_token):
                    self.assertEqual(member_token,'fixture-member')
                    self.assertEqual(record[kind+'_file'],'a1' if kind=='audio' else 'r1')
                    calls.append(kind)
                    status=audio_status if kind=='audio' else text_status
                    if status==403:raise HTTPException(403)
                    return status
                with patch.object(m,'check_detail',side_effect=AssertionError('unneeded audio detail')),patch.object(m.media,'get_media',side_effect=content):
                    for kind,expected in [('audio',audio_status),('transcript',text_status)]:
                        try:actual=m.read(self.row['key'],self.actor,kind,None)
                        except HTTPException as error:actual=error.status_code
                        self.assertEqual(actual,expected)
                self.assertEqual(calls,['audio','transcript'] if m.AUDIO in scopes.split() else ['transcript'])
                items=[dict(self.row)]
                m.annotate(items,self.s.get(h.key(self.target)),self.s,self.target,self.now)
                self.assertEqual((items[0]['audio_ready'],items[0]['transcript_ready']),(audio_status==206,text_status==200))

    def test_text_only_fails_closed_on_wrong_binding_explicit_denial_or_expiry(self):
        from app.zoom_phone import recording_key
        key=recording_key(self.target,'r1')
        m.set_session(self.target,'fixture-member',m.HISTORY+' '+m.TEXT,self.now+300,self.now)
        for row in (dict(member_binding=dict(rid='r1',call='other',element='e1')),
                    dict(owner_denied=True),dict(member_binding=dict(rid='r1',call='c1',element='other'))):
            self.s._atomic(key,lambda _:(row,None))
            with patch.object(m.media,'get_media') as content, self.assertRaises(HTTPException):
                try:m.read(self.row['key'],self.actor,'transcript',None)
                finally:content.assert_not_called()
        m.set_session(self.target,'fixture-member',m.HISTORY+' '+m.TEXT,self.now-1,self.now)
        self.assertIsNone(m.session(self.target,self.now))

    def test_revoked_session_during_transcript_fetch_cannot_return_text(self):
        def revoke(*args,**kwargs):
            m.set_session(self.target,'fixture-member',m.HISTORY,self.now+300,self.now)
            return {'text':'fixture'}
        with patch.object(m.media,'get_media',side_effect=revoke):
            with self.assertRaises(HTTPException) as error:
                m.read(self.row['key'],self.actor,'transcript',None)
        self.assertEqual(error.exception.status_code,403)

    def test_host_rejects_wrong_member_or_admin_scope(self):
        from scripts import sync_history_host as host
        self.assertTrue(host.valid_scopes(self.scopes))
        self.assertTrue(host.valid_scopes(m.HISTORY))
        for scope in (self.scopes+':admin',m.AUDIO,m.HISTORY+' phone:delete:call_recording',m.HISTORY+' phone:read:list_recordings'):
            self.assertFalse(host.valid_scopes(scope))
