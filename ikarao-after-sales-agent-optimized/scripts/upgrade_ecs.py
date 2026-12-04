#!/usr/bin/env python3
"""Upgrade an existing ECS Docker workbench, preserving gateway/config/private data.
Run as root after an isolated image test. Never prints environment values.
"""
from __future__ import annotations
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import time
import urllib.request


def docker(*args, timeout=120, capture=True):
    return subprocess.run(['docker',*args],check=True,text=True,capture_output=capture,timeout=timeout)


def inspect(name):return json.loads(docker('inspect',name).stdout)[0]


def account_signature(root):
    path=root/'workbench-users.db'
    if not path.exists():return None
    with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as db:
        # Compare the preserved identity/security fields across additive schema
        # upgrades, such as the new profile revision column.
        values=db.execute('SELECT id,username,name,password,role,active,created_at FROM users ORDER BY id').fetchall()
    return hashlib.sha256(repr(values).encode()).hexdigest(),len(values)


def protected_https(domain,secret):
    def request(path,method='GET',payload=None,cookie=None,origin=None,cron=None):
        connection=http.client.HTTPSConnection(domain,443,context=ssl.create_default_context(),timeout=20)
        connection._create_connection=lambda *a,**kw:socket.create_connection(('127.0.0.1',443),20)
        headers={}
        if origin:headers['Origin']=origin
        if cookie:headers['Cookie']=cookie
        if cron:headers['x-cron-secret']=cron
        body=json.dumps(payload).encode() if payload is not None else None
        if body is not None:headers['Content-Type']='application/json'
        connection.request(method,path,body=body,headers=headers)
        response=connection.getresponse();data=response.read();status=response.status;fields=response.getheaders();connection.close()
        return status,data,fields
    # The gateway deliberately strips the operator header on public requests.
    if request('/review/profile')[0]!=401 or request('/review/profile',cron=secret)[0]!=401:
        raise RuntimeError('Gateway is not restricting unauthenticated/operator-header access')
    if request('/review/users')[0] != 401:
        raise RuntimeError('Account administration is accessible without a session')
    status,body,_=request('/workbench')
    from pathlib import Path
    import re
    source=(Path(__file__).parents[1]/'app/static/workbench.html').read_text()
    source=source.replace('/*__FEATURES__*/',(Path(__file__).parents[1]/'app/static/workbench_features.js').read_text())
    served=body.decode()
    nonce=re.search(r'<style nonce="([^"]+)"',served)
    if status!=200 or not nonce or served.replace(nonce.group(1),'__NONCE__')!=source:
        raise RuntimeError('The public URL is not serving the exact new workbench source')
    print('Verified public source and unauthenticated access restrictions without provisioning production accounts.', flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--container',default='ikarao-agent')
    parser.add_argument('--image',required=True)
    parser.add_argument('--domain',required=True)
    parser.add_argument('--backup-dir',type=Path,required=True)
    parser.add_argument('--version',default='1.6.11')
    parser.add_argument('--product-source',type=Path)
    parser.add_argument('--product-sha256')
    parser.add_argument('--repair-customer-records',action='store_true')
    parser.add_argument('--expected-auto-drafting',choices=('paused','enabled'),default='paused',
                        help='Validate the operator-confirmed existing setting without changing it.')
    args=parser.parse_args()
    expected_auto_enabled=args.expected_auto_drafting=='enabled'
    os.umask(0o077)
    if args.product_source:
        if not args.product_sha256 or hashlib.sha256(args.product_source.read_bytes()).hexdigest()!=args.product_sha256:
            raise RuntimeError('Private product source digest mismatch')
    old=inspect(args.container)
    if not old['State']['Running']:raise RuntimeError('Existing service is not running')
    mounts=old['Mounts']
    data_mount=next((m for m in mounts if m['Destination']=='/app/.data' and m.get('RW')),None)
    if not data_mount or data_mount['Type'] not in ('volume','bind'):raise RuntimeError('Persistent data mount is required')
    root=Path(data_mount['Source'])
    if shutil.disk_usage(root).free<8*1024**3:raise RuntimeError('Less than 8 GiB free before backup/build')
    for container in json.loads(docker('inspect',*docker('ps','-q').stdout.split()).stdout):
        if container['Id']==old['Id']:continue
        if any(m['Source']==str(root) and m.get('RW') for m in container['Mounts']):
            raise RuntimeError('Another running container writes this data volume')
    env=dict(x.split('=',1) for x in old['Config']['Env'] if '=' in x)
    if not env.get('CRON_SHARED_SECRET'):raise RuntimeError('Existing private API credential is missing')
    env.update(MAIL_SYNC_ENABLED='true',MAIL_ARCHIVE_OLDER='true',ARCHIVE_STORAGE_CONFIRMED='server-volume',
               MAIL_ARCHIVE_DB_PATH='/app/.data/mail-archive.db',MAIL_ATTACHMENT_CACHE_DIR='/app/.data/mail-files',
               MAIL_ARCHIVE_MIN_FREE_BYTES=str(2*1024**3),OCR_LANGUAGES='eng+chi_sim',
               MAIL_SYNC_BATCH_SIZE='5',MAIL_SYNC_OLDER_INTERVAL='30')
    backup=args.backup_dir;backup.mkdir(parents=True,exist_ok=False);backup.chmod(0o700)
    (backup/'old-container.json').write_text(json.dumps(old))
    env_file=backup/'runtime.env'
    if any('\n' in k+v or '\r' in k+v for k,v in env.items()):raise RuntimeError('Unsupported multiline environment value')
    env_file.write_text(''.join(k+'='+v+'\n' for k,v in env.items()))
    env_file.chmod(0o600)
    old_name=args.container+'-before-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())
    old_stopped=False;old_renamed=False;new_created=False
    try:
        print('Stopping original service for a consistent private-data backup.',flush=True)
        docker('stop','--time','90',args.container,timeout=100);old_stopped=True
        signature=account_signature(root)
        archive=backup/'private-data.tar.gz'
        subprocess.run(['tar','-czf',str(archive),'-C',str(root),'.'],check=True,timeout=180)
        if not archive.exists() or archive.stat().st_size==0:raise RuntimeError('Private data backup failed')
        if args.product_source:
            # Use the final image parser with the existing private volume;
            # neither a local database nor the original XLSX enters the image.
            program="""import os,json,hashlib
from pathlib import Path
from app.product_knowledge import store,ENGINE,parse_workbook
from app.main import get_operations,get_settings
raw=Path('/private-source.xlsx').read_bytes()
kb=store();source=kb.import_source(raw,'Ikarao产品规格参数.xlsx','deployment-admin')
if source['metadata']['engine']!=ENGINE:raise RuntimeError('Existing product source uses an older parser; manual migration required')
parsed=parse_workbook(raw)
with kb.db() as db:
 rows=list(db.execute('SELECT * FROM kb_facts WHERE source_id=?',(source['id'],)))
 if len(rows)!=len(parsed['facts']):raise RuntimeError('Stored product facts do not match final parser')
 if any(r['status']!='review' for r in rows if r['location']=='Spec!C34'):raise RuntimeError('Untrusted C34 is not quarantined')
if not source['active']:source=kb.activate(source['id'],source['revision'],True,'deployment-admin')
auto=get_operations().auto_scan(get_settings().support_email)
if bool(auto.get('enabled'))!=expected_auto_enabled:raise RuntimeError('Automatic drafting differs from the operator-confirmed setting')
print(json.dumps({'source_sha':hashlib.sha256(raw).hexdigest(),'engine':ENGINE,'facts':len(rows),'models':source['metadata']['model_count'],'images_unread':source['metadata']['image_count'],'active':source['active'],'auto_drafting_enabled':bool(auto.get('enabled'))}))
"""
            program='expected_auto_enabled='+repr(expected_auto_enabled)+'\n'+program
            command=['run','--rm','--network','none','--env-file',str(env_file),'-i',
                     '--mount','type=bind,source='+str(args.product_source.resolve())+',target=/private-source.xlsx,readonly']
            for m in mounts:
                name=m.get('Name') if m['Type']=='volume' else m['Source']
                command+=['--mount',f"type={m['Type']},source={name},target={m['Destination']}"+('' if m.get('RW') else ',readonly')]
            check=subprocess.run(['docker',*command,args.image,'python','-'],input=program,text=True,capture_output=True,timeout=90)
            if check.returncode:
                (backup/'product-import-error.log').write_text(check.stdout+'\n'+check.stderr)
                raise RuntimeError('Private product import/setting verification failed; see private product-import-error.log')
            (backup/'product-import-verification.json').write_text(check.stdout)
            print('Private product import verified with final image parser.',flush=True)
        if args.repair_customer_records:
            repair="""import json,hashlib
from app.customer_profiles import store,migrate_tick
from app.main import get_operations,get_settings
s=store()
def snapshot():
 with s.db() as db:rows=list(db.execute('SELECT email,value FROM customers WHERE mailbox=?',(s.mailbox,)))
 manual=set()
 for row in rows:
  v=json.loads(row['value'])
  for key,val in v.get('fields',{}).items():
   if key in v.get('locked_fields',[]) or v.get('sources',{}).get(key,{}).get('method')=='manual':
    manual.add(hashlib.sha256(json.dumps([row['email'],'field',key,val],sort_keys=True).encode()).hexdigest())
  for r in v.get('purchases',[])+v.get('product_clues',[]):
   for key in ('product','serial_number','channel','order_number','phone','address'):
    if key in r.get('locked_fields',[]) or r.get('sources',{}).get(key,{}).get('method')=='manual':
     manual.add(hashlib.sha256(json.dumps([row['email'],r.get('id'),key,r.get(key,'')],sort_keys=True).encode()).hexdigest())
 return {r['email'] for r in rows},manual
before,manual_before=snapshot()
for _ in range(200):
 state=migrate_tick(500)
 if state.get('complete'):break
else:raise RuntimeError('Customer record repair did not complete')
after,manual_after=snapshot()
if before!=after or not manual_before.issubset(manual_after):raise RuntimeError('Customer/manual facts changed unexpectedly')
if bool(get_operations().auto_scan(get_settings().support_email).get('enabled'))!=expected_auto_enabled:raise RuntimeError('Automatic drafting differs from the operator-confirmed setting')
print(json.dumps({'complete':True,'customers_preserved':len(after),'manual_facts_preserved':len(manual_before),'scanned':state.get('scanned'),'updated':state.get('updated'),'gmail_calls':0}))
"""
            repair='expected_auto_enabled='+repr(expected_auto_enabled)+'\n'+repair
            command=['run','--rm','--network','none','--env-file',str(env_file),'-i']
            for m in mounts:
                name=m.get('Name') if m['Type']=='volume' else m['Source']
                command+=['--mount',f"type={m['Type']},source={name},target={m['Destination']}"+('' if m.get('RW') else ',readonly')]
            check=subprocess.run(['docker',*command,args.image,'python','-'],input=repair,text=True,capture_output=True,timeout=180)
            if check.returncode:
                (backup/'customer-migration-error.log').write_text(check.stdout+'\n'+check.stderr)
                raise RuntimeError('Customer record repair failed; see private customer-migration-error.log')
            (backup/'customer-migration-verification.json').write_text(check.stdout)
            print('Existing customer records repaired offline; customers and manual facts preserved.',flush=True)
        docker('rename',args.container,old_name);old_renamed=True
        docker('update','--restart=no',old_name)
        # The old writer is stopped and no other container shares the volume.
        # Recover only abandoned running jobs before starting the new worker.
        recovery="""from app.operations import OperationsStore
import os
ops=OperationsStore('sqlite',os.environ['OPERATIONS_DB_PATH'])
count=0
for row in ops.jobs():
 if row['status']=='running':
  count+=bool(ops.abandon(row['id'],row['owner']))
  ops.release('mailbox-work',row['owner'])
print('Recovered interrupted jobs:',count)
ops.close()
"""
        command=['run','--rm','--env-file',str(env_file),'-i']
        for m in mounts:
            name=m.get('Name') if m['Type']=='volume' else m['Source']
            command+=['--mount',f"type={m['Type']},source={name},target={m['Destination']}"+('' if m.get('RW') else ',readonly')]
        result=subprocess.run(['docker',*command,args.image,'python','-'],input=recovery,text=True,capture_output=True,timeout=60)
        if result.returncode:raise RuntimeError('Queue recovery failed; original data backup retained')
        print(result.stdout.strip(),flush=True)
        command=['create','--name',args.container,'--env-file',str(env_file),'--restart',old['HostConfig']['RestartPolicy']['Name'] or 'unless-stopped',
                 '--log-opt','max-size=10m','--log-opt','max-file=3']
        network=old['HostConfig']['NetworkMode']
        if network not in ('default','bridge'):command+=['--network',network]
        for port,bindings in (old['HostConfig']['PortBindings'] or {}).items():
            for b in bindings or []:
                ip=b.get('HostIp') or '0.0.0.0'
                if ':' in ip:ip='['+ip+']'
                command+=['-p',ip+':'+b['HostPort']+':'+port]
        for m in mounts:
            name=m.get('Name') if m['Type']=='volume' else m['Source']
            command+=['--mount',f"type={m['Type']},source={name},target={m['Destination']}"+('' if m.get('RW') else ',readonly')]
        command+=[args.image,*old['Config']['Cmd']]
        docker(*command);new_created=True;docker('start',args.container)
        ready=False
        for _ in range(40):
            try:
                with urllib.request.urlopen('http://127.0.0.1:8081/healthz',timeout=3) as response:value=json.load(response)
                if value.get('version')==args.version:ready=True;break
            except Exception:pass
            time.sleep(1)
        if not ready:raise RuntimeError('New version did not become healthy')
        protected_https(args.domain,env['CRON_SHARED_SECRET'])
        if account_signature(root)!=signature:raise RuntimeError('Account rows changed during deployment')
        record={'version':args.version,'image':args.image,'container':args.container,'previous_container':old_name,
                'backup':str(backup),'data_volume':data_mount.get('Name') or str(root),
                'public_url':'https://'+args.domain+'/workbench','verified_at':time.time(),
                'account_count':signature[1] if signature else 0}
        (backup/'deployment-result.json').write_text(json.dumps(record))
        Path('/opt/ikarao-workbench-current.json').write_text(json.dumps(record))
        print('UPGRADE VERIFIED:',json.dumps({k:v for k,v in record.items() if k!='account_count'}),flush=True)
        print('Existing account rows preserved:',record['account_count'],flush=True)
    except BaseException:
        print('Upgrade validation failed; restoring the previous container with the same data volume.',flush=True)
        if new_created:
            subprocess.run(['docker','stop','--time','60',args.container],capture_output=True,timeout=75)
            subprocess.run(['docker','rm',args.container],capture_output=True,timeout=30)
        if old_renamed:docker('rename',old_name,args.container)
        if old_stopped:
            docker('update','--restart',old['HostConfig']['RestartPolicy']['Name'] or 'unless-stopped',args.container)
            docker('start',args.container)
        raise

if __name__=='__main__':main()
