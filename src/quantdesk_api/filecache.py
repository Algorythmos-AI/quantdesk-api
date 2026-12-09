"""Parsed policy and key files, kept in memory while the file on disk is the same file.

Every call still looks at the file (`lstat` and `stat`); what is saved is reading and parsing it again. An entry is used
only while the file's identity is unchanged: link inode and mode, target device and inode, size and mtime in
nanoseconds, and the change time (ctime) in nanoseconds, so an in-place rewrite that puts the old mtime back is
still seen. Two more rules keep it fail-closed:

  * a file that cannot be stat'ed has no entry: the loader runs and raises what it always raised, so a removed keys or
    scopes file is refused at once and the last good copy is never served;
  * a file changed less than `SETTLE_S` ago is read every time and nothing read then is kept, so a second edit
    inside one timestamp tick of a coarse filesystem cannot hide behind the first. "Changed" is the later of the mtime
    and the ctime: a writer can set the mtime back (`cp -p`, `rsync -t`, `touch -r`), never the ctime.

A loader that raises caches nothing. One cache per app (`AppState.files`), safe across the worker threads.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

SETTLE_S: Final = 2.0

_Identity = tuple[int, int, int, int, int, int, int]


def _identity(path: Path) -> tuple[_Identity, bool] | None:
    try:
        link, target = path.lstat(), path.stat()
    except OSError:
        return None
    ident = (
        link.st_ino,
        link.st_mode,
        target.st_dev,
        target.st_ino,
        target.st_size,
        target.st_mtime_ns,
        target.st_ctime_ns,
    )
    return ident, time.time_ns() - _changed_ns(target) > SETTLE_S * 1e9


def _changed_ns(st: os.stat_result) -> int:
    """When the file last changed: the later of its mtime and its ctime."""
    return max(st.st_mtime_ns, st.st_ctime_ns)


class FileCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[_Identity, Any]] = {}

    def get[T](self, name: str, path: Path, load: Callable[[], T]) -> T:
        """`load()`'s value for `path`, from memory when the file is unchanged and settled. `name` keeps two parsers of
        one path apart."""
        key = (name, str(path))
        seen = _identity(path)  # before the read: a change during the read is caught by the next call
        if seen is None:
            with self._lock:
                self._entries.pop(key, None)
            return load()
        ident, settled = seen
        if settled:
            with self._lock:
                hit = self._entries.get(key)
            if hit is not None and hit[0] == ident:
                value: T = hit[1]
                return value
        try:
            value = load()
        except BaseException:
            with self._lock:
                self._entries.pop(key, None)
            raise
        with self._lock:
            if settled:  # a value read while the file may still change is never kept
                self._entries[key] = (ident, value)
            else:
                self._entries.pop(key, None)
        return value
