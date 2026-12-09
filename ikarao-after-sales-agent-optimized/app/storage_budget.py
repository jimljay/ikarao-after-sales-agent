"""Only disposable, hashed inbound Gmail cache files belong to this collector."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time

_MIB = 1024**2
_mutex = threading.Lock()
_ENTRY = re.compile(r'([a-f0-9]{64})\.(bin|json)')
_TEMP = re.compile(r'\.incoming-[a-z0-9_]{8}')


def setting(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def disk_state(path, incoming=0):
    usage = shutil.disk_usage(path)
    free = max(0, usage.free - incoming)
    percent = (usage.used + incoming) * 100 / max(1, usage.used + usage.free)
    emergency = max(512*_MIB, setting('MAIL_CRITICAL_FREE_BYTES', 512*_MIB))
    reserve = max(emergency, setting('MAIL_ARCHIVE_MIN_FREE_BYTES', 2048*_MIB))
    level = ('critical' if percent >= 90 or free <= emergency else
             'high' if percent >= 80 or free <= reserve else
             'warning' if percent >= 70 else 'normal')
    return dict(level=level, used_percent=round(percent, 2), free_bytes=free,
                reserve_bytes=reserve, cache_allowed=level in ('normal','warning'),
                upload_allowed=level != 'critical')


@contextmanager
def locked(folder):
    # One writer for the whole cache, across inboxes and server processes.
    with _mutex:
        if folder.is_symlink():
            raise OSError('invalid cache directory')
        with os.fdopen(
            os.open(folder/'.cache.lock', os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0), 0o600),'r+b'
        ) as lock:
            if os.name == 'posix':
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _trim(folder, incoming=0):
    now = time.time()
    ttl = setting('MAIL_ATTACHMENT_CACHE_TTL_HOURS', 24*30)*3600
    quota = setting('MAIL_ATTACHMENT_CACHE_MAX_BYTES', 2*1024**3)
    state = disk_state(folder, incoming)
    entries = {}
    total = removed = 0
    with os.scandir(folder) as files:
        for f in files:
            if not f.is_file(follow_symlinks=False):
                continue
            match = _ENTRY.fullmatch(f.name)
            if not match:
                if _TEMP.fullmatch(f.name) and f.stat().st_mtime < now-3600:
                    Path(f.path).unlink(missing_ok=True)
                continue
            stat = f.stat(follow_symlinks=False)
            entries.setdefault(match[1], []).append((Path(f.path), stat.st_mtime, stat.st_size))
            total += stat.st_size
    # Under pressure evict oldest pairs only until disk falls below high water.
    for pair in sorted(entries.values(), key=lambda p: max(x[1] for x in p)):
        age = now - max(x[1] for x in pair)
        expired = age >= ttl or (len(pair) == 1 and age > 3600)
        if not expired and total+incoming <= quota and state['cache_allowed']:
            continue
        for path, _, size in pair:
            path.unlink(missing_ok=True)
            total -= size
        removed += 1
        if not state['cache_allowed']:
            state = disk_state(folder, incoming)
    return {'removed':removed,'bytes':total,'allowed':total+incoming <= quota and state['cache_allowed']}


def sweep_cache():
    directory = os.getenv('MAIL_ATTACHMENT_CACHE_DIR')
    if not directory or not Path(directory).is_dir():
        return {'removed':0,'bytes':0,'allowed':False}
    with locked(Path(directory)):
        return _trim(Path(directory))


def load(cache, limit):
    with locked(cache.parent):
        binary, meta = cache.with_suffix('.bin'), cache.with_suffix('.json')
        if any(p.is_symlink() or not p.is_file() for p in (binary, meta)):
            return None
        stat = binary.stat()
        if stat.st_size > limit or meta.stat().st_size > 65536:
            return None
        if time.time()-stat.st_mtime >= setting('MAIL_ATTACHMENT_CACHE_TTL_HOURS',720)*3600:
            return None
        info = json.loads(meta.read_bytes())
        result = {'filename':info['filename'],'mime_type':info['mime_type'],'data':binary.read_bytes()}
        if time.time()-stat.st_mtime > 3600:
            try:
                binary.touch()
            except OSError:
                pass
        return result


def save(cache, content, meta):
    folder = cache.parent
    encoded = json.dumps(meta).encode()
    size = len(content)+len(encoded)
    if not setting('MAIL_ATTACHMENT_CACHE_TTL_HOURS',720):return
    if size > setting('MAIL_ATTACHMENT_CACHE_MAX_BYTES', 2*1024**3) or len(encoded)>65536:
        return
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(folder):
        if not _trim(folder, size)['allowed']:
            return
        # Metadata is the commit marker. Never serve a mixed pair after interruption.
        marker = cache.with_suffix('.json')
        marker.unlink(missing_ok=True)
        for dest, value in ((cache.with_suffix('.bin'),content),(marker,encoded)):
            with tempfile.NamedTemporaryFile(dir=folder,prefix='.incoming-',delete=False) as tmp:
                path = Path(tmp.name)
                try:
                    tmp.write(value)
                    tmp.flush()
                    path.replace(dest)
                finally:
                    path.unlink(missing_ok=True)
