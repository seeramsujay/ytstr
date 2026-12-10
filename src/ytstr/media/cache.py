"""On-disk audio cache, bounded by size and shared between sessions."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Collection, Iterator
from pathlib import Path

from ytstr.config import CACHE_DIR, CACHE_LIMIT_BYTES

_MIN_BYTES = 1024  # anything smaller is a failed download


def safe_filename(name: str) -> str:
    """Make a string safe to use as a file name on any platform."""
    cleaned = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    while len(cleaned.encode()) > 200:
        cleaned = cleaned[:-1]
    return cleaned or "untitled"


class AudioCache:
    """Least-recently-used cache of audio files, keyed by video id.

    Files only appear under their final name once complete: downloads happen in
    a private staging directory, which is removed on close.
    """

    def __init__(self, root: Path = CACHE_DIR, limit: int = CACHE_LIMIT_BYTES):
        self.limit = limit
        self.keep: frozenset[str] = frozenset()  # tracks in use, which must not be evicted
        self._pins: Counter[str] = Counter()  # likewise, for as long as something is reading them
        self._lock = threading.Lock()
        self.dir = root / "audio"
        self.dir.mkdir(parents=True, exist_ok=True)
        for stale in root.glob("staging-*"):  # left behind by a session that was killed
            with contextlib.suppress(OSError):
                if time.time() - stale.stat().st_mtime > 86400 and (fd := _lock(stale)) is not None:
                    shutil.rmtree(stale, ignore_errors=True)
                    os.close(fd)
        self.staging = Path(tempfile.mkdtemp(prefix="staging-", dir=root))
        self._staging_lock = _lock(self.staging)  # tells other sessions that this one is alive

    def get(self, track_id: str) -> Path | None:
        """Path of a cached track, marking it recently used."""
        key = safe_filename(track_id)
        for path in self.dir.glob(f"{_glob_escape(key)}.*"):
            with contextlib.suppress(OSError):
                if path.stem == key and path.stat().st_size >= _MIN_BYTES:
                    os.utime(path)
                    return path
        return None

    @contextlib.contextmanager
    def pinned(self, track_id: str) -> Iterator[None]:
        """Keep a track from being evicted meanwhile."""
        with self._lock:
            self._pins[track_id] += 1
        try:
            yield
        finally:
            with self._lock:
                self._pins[track_id] -= 1

    def put(self, track_id: str, staged: Path) -> Path:
        """Move a finished download into the cache, making room for it."""
        dest = self.dir / f"{safe_filename(track_id)}{staged.suffix}"
        os.replace(staged, dest)
        self.trim(self.keep | {track_id})
        return dest

    def discard(self, track_id: str) -> None:
        """Delete a cached track, e.g. because it would not play."""
        if path := self.get(track_id):
            path.unlink(missing_ok=True)

    def trim(self, keep: Collection[str] = ()) -> None:
        """Delete the least recently used files over the size limit, sparing ``keep``."""
        with self._lock:
            pinned = [k for k, count in self._pins.items() if count > 0]
        keep_keys = {safe_filename(k) for k in (*keep, *pinned)}
        entries = []
        for path in self.dir.iterdir():
            with contextlib.suppress(OSError):
                st = path.stat()
                entries.append((st.st_mtime, st.st_size, path))
        total = sum(size for _, size, _ in entries)
        for _, size, path in sorted(entries, key=lambda e: e[0]):
            if total <= self.limit:
                break
            if path.stem in keep_keys:
                continue
            with contextlib.suppress(OSError):
                path.unlink()
                total -= size

    def close(self) -> None:
        shutil.rmtree(self.staging, ignore_errors=True)
        if self._staging_lock is not None:
            os.close(self._staging_lock)
            self._staging_lock = None


def _lock(directory: Path) -> int | None:
    """Lock a directory until the returned descriptor is closed. None if it is already locked."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _glob_escape(s: str) -> str:
    return re.sub(r"([*?[])", r"[\1]", s)
