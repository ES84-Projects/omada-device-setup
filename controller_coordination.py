"""One reentrant configuration window per site, shared by local Python processes."""
from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path
import threading
import time

from omada_api import OmadaApiError


_LOCKS={}
_GUARD=threading.Lock()
_LOCAL=threading.local()
LOCK_DIRECTORY=Path(__file__).resolve().parent/'instance'/'configuration-locks'


@contextmanager
def _process_site_lock(site_id, on_wait):
    """Keep lock files in place: unlinking them would split the lock between inodes."""
    handle=None
    acquired=False
    try:
        LOCK_DIRECTORY.mkdir(parents=True,exist_ok=True)
        filename=hashlib.sha256(str(site_id).encode('utf-8')).hexdigest()+'.lock'
        handle=open(LOCK_DIRECTORY/filename,'a+b',buffering=0)
        if os.fstat(handle.fileno()).st_size==0:
            handle.write(b'\0')
        if os.name=='nt':
            import msvcrt
            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            def acquire():fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            def release():fcntl.flock(handle.fileno(),fcntl.LOCK_UN)
        while True:
            try:
                acquire()
                acquired=True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):
                    raise
                on_wait()
                time.sleep(.1)
        yield
    except OSError:
        if acquired:
            raise
        raise OmadaApiError('The shared local configuration lock is unavailable; no further configuration was sent.') from None
    finally:
        if handle:
            try:
                if acquired:release()
            finally:
                handle.close()


@contextmanager
def site_configuration_lock(site_id, *, on_wait=None):
    # The thread lock handles local threads; the OS lock also covers the CLI.
    key=str(site_id)
    with _GUARD:
        lock=_LOCKS.setdefault(key,threading.RLock())
    last_notice=None
    def notice():
        nonlocal last_notice
        current=time.monotonic()
        if on_wait and (last_notice is None or current-last_notice>=10):
            on_wait()
            last_notice=current
    while not lock.acquire(timeout=1):
        notice()
    try:
        held=getattr(_LOCAL,'held',None)
        if held is None:
            held=_LOCAL.held=set()
        if key in held:
            yield
        else:
            with _process_site_lock(key,notice):
                held.add(key)
                try:yield
                finally:held.remove(key)
    finally:
        lock.release()
