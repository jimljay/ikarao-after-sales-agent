#!/usr/bin/env python3
"""Online SQLite snapshot, encrypted local rotation and isolated restore drills."""
from __future__ import annotations
import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
import uuid

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC=b'IKA-BACKUP-1\n'
BLOCK=1024*1024
MANIFEST='.ikarao-snapshot.json'
NAME=re.compile(r'ikarao-(\d{8})T\d{6}Z-[a-f0-9]{32}\.ika')
RESERVE=2*1024**3


def require(ok):
    if not ok:raise RuntimeError('Backup safety check failed')


def key_bytes(path):
    info=path.lstat()
    require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077 and info.st_size==32)
    return path.read_bytes()


def digest(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def crypt(source,dest,key,decrypt=False):
    with source.open('rb') as src,dest.open('xb') as out:
        if decrypt:
            require(src.read(len(MAGIC))==MAGIC)
            nonce=src.read(12)
            n=src.seek(-16,2)-len(MAGIC)-12
            require(n>0)
            tag=src.read(16)
            src.seek(len(MAGIC)+12)
            ctx=Cipher(algorithms.AES(key),modes.GCM(nonce,tag)).decryptor()
        else:
            nonce=os.urandom(12)
            n=source.stat().st_size
            out.write(MAGIC+nonce)
            ctx=Cipher(algorithms.AES(key),modes.GCM(nonce)).encryptor()
        ctx.authenticate_additional_data(MAGIC)
        while n:
            chunk=src.read(min(BLOCK,n))
            require(chunk)
            n-=len(chunk)
            out.write(ctx.update(chunk))
        out.write(ctx.finalize())
        if not decrypt:out.write(ctx.tag)
        out.flush()
        os.fsync(out.fileno())


def scan(root):
    files={}
    for path in root.rglob('*'):
        rel=path.relative_to(root)
        if rel.parts[0]=='mail-files':continue
        info=path.lstat()
        if stat.S_ISDIR(info.st_mode):continue
        require(stat.S_ISREG(info.st_mode) and str(rel)!=MANIFEST)
        files[str(rel)]=(info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
    return files


def sqlite_files(root,files):
    result=set()
    for rel in files:
        if rel.endswith(('-shm','-wal','-journal')):continue
        with (root/rel).open('rb') as stream:
            if stream.read(16)==b'SQLite format 3\0':result.add(rel)
            elif rel.endswith(('.db','.sqlite','.sqlite3')):raise RuntimeError('Invalid SQLite header')
    return result


def stable(files,dbs):
    transient={rel+suffix for rel in dbs for suffix in ('-shm','-wal','-journal')}
    return {k:v for k,v in files.items() if k not in dbs and k not in transient}


def check_database(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        require(db.execute('PRAGMA integrity_check').fetchall()==[('ok',)])
        return sorted(row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))


def snapshot(root,target):
    files=scan(root)
    dbs=sqlite_files(root,files)
    require(dbs and 'workbench-users.db' in dbs)
    plain=stable(files,dbs)
    deadline=time.monotonic()+600
    def progress(*args):
        if time.monotonic()>deadline:raise TimeoutError('Snapshot budget exceeded')
    # Pin all reads during a common quiet interval. No writer freeze, no raw WAL copying.
    with ExitStack() as pool:
        def open_db(rel):
            conn=pool.enter_context(closing(sqlite3.connect((root/rel).resolve().as_uri()+'?mode=ro',uri=True,timeout=3)))
            conn.execute('PRAGMA query_only=ON')
            return conn
        watchers={k:open_db(k) for k in sorted(dbs)}
        def versions():
            return {k:db.execute('PRAGMA data_version').fetchone()[0] for k,db in watchers.items()}
        before=versions()
        readers={k:open_db(k) for k in watchers}
        for db in readers.values():
            db.execute('BEGIN')
            db.execute('SELECT count(*) FROM sqlite_master').fetchone()
        require(versions()==before)
        for rel,db in readers.items():
            dest=target/rel
            dest.parent.mkdir(parents=True,exist_ok=True)
            with closing(sqlite3.connect(dest)) as out:
                db.backup(out,pages=256,progress=progress)
                out.execute('PRAGMA journal_mode=DELETE')
    for rel in plain:
        dest=target/rel
        dest.parent.mkdir(parents=True,exist_ok=True)
        with os.fdopen(os.open(root/rel,os.O_RDONLY|os.O_NOFOLLOW),'rb') as src,dest.open('xb') as out:
            shutil.copyfileobj(src,out,BLOCK)
    after=scan(root)
    require(plain==stable(after,dbs) and all(files[k][0]==after[k][0] for k in dbs))
    tables={rel:check_database(target/rel) for rel in dbs}
    require('users' in tables['workbench-users.db'])
    names=sorted(set(plain)|dbs)
    (target/MANIFEST).write_text(json.dumps({'tables':tables,'sha256':{rel:digest(target/rel) for rel in names}}))


def verify(archive,key,work,restore=None):
    with tempfile.TemporaryDirectory(dir=work) as folder:
        folder=Path(folder)
        bundle=folder/'data.tar.gz'
        crypt(archive,bundle,key,True)  # authenticate before any extraction
        dest=folder/'restored'
        dest.mkdir(mode=0o700)
        with tarfile.open(bundle,'r:gz') as tar:
            for member in tar:
                rel=Path(member.name)
                require(member.isfile() and not rel.is_absolute() and '..' not in rel.parts)
                path=dest/rel
                path.parent.mkdir(parents=True,exist_ok=True)
                with tar.extractfile(member) as src,path.open('xb') as out:
                    shutil.copyfileobj(src,out,BLOCK)
        manifest=json.loads((dest/MANIFEST).read_text())
        require(set(scan_restored(dest))==set(manifest['sha256']))
        for rel,expected in manifest['sha256'].items():require(digest(dest/rel)==expected)
        require('users' in manifest['tables']['workbench-users.db'])
        for rel,tables in manifest['tables'].items():require(check_database(dest/rel)==tables)
        if restore:
            require(not restore.exists() and not restore.is_symlink())
            (dest/MANIFEST).unlink()
            dest.rename(restore)
        return len(manifest['tables'])


def scan_restored(dest):
    return [str(p.relative_to(dest)) for p in dest.rglob('*') if p.is_file() and p.name!=MANIFEST]


def managed(folder):
    return sorted((p for p in folder.iterdir() if NAME.fullmatch(p.name) and p.is_file() and not p.is_symlink()),reverse=True)


def expired(paths):
    days=set()
    weeks=set()
    for path in sorted(paths,reverse=True):
        day=datetime.strptime(NAME.fullmatch(path.name)[1],'%Y%m%d').date()
        week=day.isocalendar()[:2]
        keep=(day not in days and len(days)<7) or (week not in weeks and len(weeks)<4)
        days.add(day)
        weeks.add(week)
        if not keep:yield path


def publish(src,target):
    # Never expose a partially copied file under a valid archive name.
    with tempfile.NamedTemporaryFile(dir=target.parent,delete=False) as tmp:
        path=Path(tmp.name)
        try:
            with src.open('rb') as stream:shutil.copyfileobj(stream,tmp,BLOCK)
            tmp.flush()
            os.fsync(tmp.fileno())
            require(digest(path)==digest(src))
            os.link(path,target)
        finally:path.unlink(missing_ok=True)
    fd=os.open(target.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def backup(root,output,key,offsite=None):
    require(root.is_dir() and root!=output and root not in output.parents)
    if offsite:
        require(offsite.is_mount() and offsite!=output and root not in (offsite,*offsite.parents))
    estimate=sum(row[1] for row in scan(root).values())
    require(shutil.disk_usage(output).free>RESERVE+4*estimate)
    name=datetime.now(timezone.utc).strftime('ikarao-%Y%m%dT%H%M%SZ-')+uuid.uuid4().hex+'.ika'
    with tempfile.TemporaryDirectory(dir=output) as temp:
        folder=Path(temp)
        data=folder/'snapshot'
        data.mkdir()
        snapshot(root,data)
        bundle=folder/'data.tar.gz'
        with tarfile.open(bundle,'w:gz',compresslevel=3) as tar:
            for path in data.rglob('*'):
                if path.is_file():tar.add(path,arcname=str(path.relative_to(data)),recursive=False)
        shutil.rmtree(data)
        encrypted=folder/name
        crypt(bundle,encrypted,key)
        bundle.unlink()
        count=verify(encrypted,key,folder)
        publish(encrypted,output/name)
        if offsite:publish(encrypted,offsite/name)
    # Lost keys or foreign archives must never cause rotation of the old set.
    old=list(expired(managed(output)))
    for path in old:
        with tempfile.TemporaryDirectory(dir=output) as tmp:crypt(path,Path(tmp)/'authenticated',key,True)
    for path in old:path.unlink()
    return count


def main():
    import fcntl
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['backup','verify','restore'])
    for item in ['root','output','key','archive','offsite','destination']:
        parser.add_argument('--'+item,type=Path,required=item in ('output','key'))
    args=parser.parse_args()
    output=args.output.resolve()
    if args.root:
        require(args.root.resolve() not in (output,*output.parents,*args.key.resolve().parents))
    require(output not in args.key.resolve().parents)
    key=key_bytes(args.key)
    output.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(not output.stat().st_mode & 0o077)
    with (output/'.backup.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.action=='backup':
            require(args.root and not args.destination)
            count=backup(args.root.resolve(),output,key,args.offsite)
        else:
            require(bool(args.destination)==(args.action=='restore'))
            count=verify(args.archive or managed(output)[0],key,output,args.destination)
    print('Verified SQLite databases:',count)


if __name__=='__main__':
    try:main()
    except Exception as exc:raise SystemExit('Backup operation failed: '+type(exc).__name__) from None
