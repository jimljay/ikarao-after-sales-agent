"""Short, opt-in raw IG captures. The diagnostic directory is operator-provisioned."""
import asyncio
import hashlib
import logging
import os
import stat
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

log = logging.getLogger('ikarao.meta.webhook')
PREFIX = 'ig-delivery-'
TTL = 3600
MAX_FILES = 16
MAX_BYTES = 16 * 1024 * 1024


def maintain(body=None, *, now=None):
    value = os.getenv('META_WEBHOOK_DIAGNOSTIC_DIR')
    if not value or os.name != 'posix':
        return
    import fcntl
    now = time.time() if now is None else now
    directory = Path(value)
    # Fail closed on missing directory, symlink, incorrect owner or shared access.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not directory.is_absolute() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError('private_directory_required')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        kept = []
        for name in os.listdir(fd):
            if not name.startswith(PREFIX) or not name.endswith('.json'):
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            if now - info.st_mtime >= TTL:
                os.unlink(name, dir_fd=fd)
            else:
                kept.append(info.st_size)
        if body is None:
            return
        until = int(os.getenv('META_WEBHOOK_DIAGNOSTIC_UNTIL','0'))
        if not 0 < until - now <= TTL or len(kept) >= MAX_FILES or sum(kept) + len(body) > MAX_BYTES:
            return
        name = PREFIX + hashlib.sha256(body).hexdigest() + '.json'
        try:
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        except FileExistsError:
            return
        try:
            with os.fdopen(out, 'wb') as file:
                file.write(body)
        except OSError:
            os.unlink(name, dir_fd=fd)
            raise
    finally:
        os.close(fd)


def safe_maintain(body=None):
    try:
        maintain(body)
    except (OSError, ValueError):
        log.warning('meta_webhook private_capture_unavailable')


@asynccontextmanager
async def lifespan(app):
    async def clean():
        while True:
            await asyncio.to_thread(safe_maintain)
            await asyncio.sleep(60)
    task = asyncio.create_task(clean()) if os.getenv('META_WEBHOOK_DIAGNOSTIC_DIR') else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
