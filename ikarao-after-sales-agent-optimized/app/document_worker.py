"""Bounded subprocess for attachment decoding. No application credentials in env."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

from app.storage_budget import setting

CAPACITY = max(1, min(4, setting('DOCUMENT_WORKERS', 2)))
SLOTS = threading.BoundedSemaphore(CAPACITY)
BATCHES = threading.BoundedSemaphore(CAPACITY)
MAX_OUTPUT = 96*1024**2
MAX_INPUT = 50*1024**2


@contextmanager
def slot():
    if not SLOTS.acquire(blocking=False):
        raise TimeoutError('document workers busy')
    try:
        if os.name != 'posix':
            yield
            return
        import fcntl
        base = Path(tempfile.gettempdir())/('ikarao-doc-'+str(os.getuid()))
        base.mkdir(mode=0o700,exist_ok=True)
        if base.is_symlink() or base.stat().st_uid!=os.getuid() or base.stat().st_mode & 0o077:
            raise OSError('unsafe document lock directory')
        for i in range(CAPACITY):
            with (base/str(i)).open('a+b') as lock:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        raise TimeoutError('document workers busy')
    finally:
        SLOTS.release()


def run(command, data, timeout, env, cwd):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True,
                          cwd=cwd,env=env) as proc:
        try:
            proc.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError('document deadline') from None
        finally:
            # Also kill orphan OCR descendants on native decoder failure.
            try:
                if os.name=='posix':
                    os.killpg(proc.pid,signal.SIGKILL)
                elif proc.poll() is None:
                    proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
        if proc.returncode:
            raise TimeoutError('document process exited')


def decode(data,filename,mime,preview=False,page=None,*,single_image=False):
    operation = 'single_image' if single_image else 'preview' if preview else 'read'
    return _request(data, operation, filename, mime, page)


def vision_thumbnail(data):
    return _request(data, 'vision_thumbnail')


def _request(data, operation, filename='', mime='', page=None):
    from app.document_reading import DocumentError,UnsupportedFormat
    if len(data)>MAX_INPUT:
        raise DocumentError('文件超过处理上限。')
    timeout=max(1,min(180,setting('DOCUMENT_TIMEOUT_SECONDS',60)))
    env={k:os.environ[k] for k in ('PATH','LANG','TESSDATA_PREFIX','OCR_LANGUAGES','PYTHONPATH') if k in os.environ}
    env.update(OMP_THREAD_LIMIT='1',OPENBLAS_NUM_THREADS='1',MKL_NUM_THREADS='1',PYTHONNOUSERSITE='1')
    with slot(), tempfile.TemporaryDirectory(prefix='decode-') as temp:
        env.update(HOME=temp,TMPDIR=temp)
        request=Path(temp)/'request'
        request.write_text(json.dumps([operation,filename,mime,page,timeout,
                                     max(256,min(2048,setting('DOCUMENT_MEMORY_MIB',768)))]))
        run([sys.executable,'-B','-m','app.document_worker',temp],data,timeout,env,Path(__file__).resolve().parents[1])
        path=Path(temp)/'result'
        if path.stat().st_size>MAX_OUTPUT:
            raise DocumentError('预览文件超过上限。')
        with path.open('rb') as stream:
            if stream.read(1)==b'B':
                return stream.read()
            kind,value=json.load(stream)
        if kind=='ok':return value
        if kind=='timeout':raise TimeoutError('document timeout')
        if kind=='unsupported':raise UnsupportedFormat(value)
        raise DocumentError(value)


def child(folder):
    operation,filename,mime,page,timeout,memory=json.loads((folder/'request').read_text())
    if os.name=='posix':
        import resource
        for key,limit in [(resource.RLIMIT_CORE,0),(resource.RLIMIT_CPU,timeout),(resource.RLIMIT_FSIZE,MAX_OUTPUT)]:
            hard=resource.getrlimit(key)[1]
            resource.setrlimit(key,(min(limit,hard) if hard>=0 else limit,hard))
        if sys.platform.startswith('linux'):
            size=memory*1024**2
            resource.setrlimit(resource.RLIMIT_AS,(size,size))
    from app import document_reading as docs
    data=sys.stdin.buffer.read(MAX_INPUT+1)
    try:
        if operation == 'vision_thumbnail':
            result = docs._thumbnail_local(data)
        elif operation == 'preview':
            result = docs._preview_local(data, filename, mime, page)
        else:
            result = docs._read_local(data, filename, mime, single_image=operation=='single_image')
        if isinstance(result,bytes):
            (folder/'result').write_bytes(b'B'+result)
            return
        payload=('ok',result)
    except docs.UnsupportedFormat as exc:
        payload=('unsupported',str(exc))
    except docs.DocumentError as exc:
        payload=('error',str(exc))
    except (TimeoutError,subprocess.TimeoutExpired,MemoryError):
        payload=('timeout','')
    except Exception:
        payload=('error','文档解析失败，请人工核查。')
    (folder/'result').write_bytes(b'J'+json.dumps(payload,ensure_ascii=False).encode())


if __name__=='__main__':
    child(Path(sys.argv[1]))
