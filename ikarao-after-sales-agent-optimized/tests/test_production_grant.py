import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import httpx
from app import lookup_service_auth as auth, company_device_lookup as devices


class ProductionGrant(unittest.TestCase):
    def test_private_mount_and_single_reauthentication(self):
        cfg={'environment':'production','url':devices.PRODUCTION_URL,'mailbox_ids':['default']}
        serial='BKS1f26120344790'
        with tempfile.TemporaryDirectory() as tmp:
            grant=Path(tmp)/'credential.json'
            with patch.dict(os.environ,{'COMPANY_SN_PRODUCTION_CREDENTIAL_FILE':str(grant)},clear=True):
                self.assertIsNone(auth.account('COMPANY_SN_PRODUCTION'))
                grant.write_text(json.dumps({'username':'synthetic','password':'local-credential'}))
                grant.chmod(0o644)
                self.assertIsNone(auth.account('COMPANY_SN_PRODUCTION'))
                grant.chmod(0o400)
                self.assertIsNone(auth.account('METABASE'))
                seen=[]
                def server(req):
                    self.assertEqual(req.url.host,'admin-api.ikarao.com')
                    seen.append(req.url.path)
                    if req.url.path=='/login':
                        return httpx.Response(200,json={'code':200,'token':'fake-session-'+str(len(seen))})
                    if req.url.path=='/logout':
                        return httpx.Response(200)
                    self.assertEqual(req.url.path,'/sysDevice/list')
                    self.assertEqual(json.loads(req.content)['sn'],serial)
                    if len(seen)==2:return httpx.Response(401)
                    return httpx.Response(200,json={'code':200,'data':{'total':1,'records':[{
                        'sn':serial,'actAt':'2026-02-15','address':'private','email':'private'}]}})
                client=httpx.Client
                with patch.object(httpx,'Client',side_effect=lambda **kw:client(**kw,transport=httpx.MockTransport(server))):
                    value=devices.fetch(cfg,serial,transport=httpx.MockTransport(server))
                self.assertEqual(value,{'status':'found','first_activated_at':'2026-02-15'})
                self.assertEqual(seen,['/login','/sysDevice/list','/logout']*2)
