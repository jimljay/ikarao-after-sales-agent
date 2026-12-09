"""Cache successful additive schema initialization only for the same physical DB."""
import os
import threading
from functools import wraps

_lock = threading.RLock()
_ready = {}


def once(fn):
    @wraps(fn)
    def init(self, *args, **kwargs):
        key = (fn, os.path.abspath(self.path), getattr(self, 'mailbox', ''))
        with _lock:
            try:
                tag = os.stat(self.path)
                if tag.st_size and _ready.get(key) == (tag.st_dev, tag.st_ino):
                    return
            except FileNotFoundError:
                pass
            fn(self, *args, **kwargs)
            tag = os.stat(self.path)
            _ready[key] = tag.st_dev, tag.st_ino
    return init
