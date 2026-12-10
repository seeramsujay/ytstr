"""yt-dlp, run as a subprocess.

Importing yt-dlp costs ~25 MB and one YouTube extraction grows that to ~60 MB
which Python never gives back. A child process returns all of it on exit, and
unlike a thread it can be killed the moment its result is no longer wanted.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

from ytstr.audio.ffmpeg import FFmpegError, ffmpeg, probe_tag
from ytstr.core.types import Track
from ytstr.media.cache import AudioCache, safe_filename

# In a PyInstaller build sys.executable is ytstr itself; see __main__.py.
WORKER_FLAG = "--internal-yt-dlp"

MAX_CACHED_SECONDS = 20 * 60  # longer tracks are streamed, never downloaded
_MAX_FILESIZE = "64M"
_FORMAT = "bestaudio/best"
_SEARCH_RESULTS = 10


class FetchError(RuntimeError):
    """yt-dlp could not do what was asked."""


class Cancelled(FetchError):
    """The operation was cancelled before it finished."""


def _command() -> list[str]:
    worker = [sys.executable, WORKER_FLAG] if getattr(sys, "frozen", False) else [sys.executable, "-m", "yt_dlp"]
    # yt-dlp needs a JavaScript runtime for YouTube and only looks for deno by default.
    js = ["--js-runtimes", "node"] if shutil.which("node") else []
    return [*worker, "--ignore-config", "--quiet", "--no-warnings", "--no-playlist", "--socket-timeout", "15", *js]


def _kill(proc: subprocess.Popen) -> None:
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)  # includes any JS runtime or ffmpeg it started


def run(args: list[str], cancel: threading.Event | None = None, timeout: float = 60.0) -> str:
    """Run yt-dlp and return its stdout."""
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")
    proc = subprocess.Popen(
        [*_command(), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    waited = 0.0
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                waited += 0.2
                if cancel is not None and cancel.is_set():
                    raise Cancelled("cancelled") from None
                if waited >= timeout:
                    raise FetchError("timed out") from None
    except BaseException:
        _kill(proc)
        proc.wait()
        raise
    if proc.returncode != 0:
        lines = [ln for ln in err.decode("utf-8", "replace").splitlines() if ln.strip()]
        raise FetchError(lines[-1].removeprefix("ERROR: ") if lines else "yt-dlp failed")
    return out.decode("utf-8", "replace")


def _track(entry: dict) -> Track | None:
    video_id = entry.get("id")
    if not video_id:
        return None
    try:
        duration = max(0.0, float(entry.get("duration") or 0))
    except (TypeError, ValueError):
        duration = 0.0
    artist = entry.get("artist") or entry.get("channel") or entry.get("uploader")
    return Track(
        id=str(video_id),
        title=str(entry.get("title") or "Unknown Title"),
        artist=str(artist) if artist else None,
        duration_sec=duration,
    )


@contextlib.contextmanager
def _holding(lock: threading.Lock, cancel: threading.Event | None) -> Iterator[None]:
    """Hold a lock, giving up the wait for it if cancelled."""
    while not lock.acquire(timeout=0.1):
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
    try:
        yield
    finally:
        lock.release()


class Downloader:
    """Looks up, streams and downloads tracks."""

    def __init__(self, cache: AudioCache):
        self.cache = cache
        self._lock = threading.Lock()
        self._fetching: dict[str, threading.Lock] = {}
        self._saving = threading.Lock()

    def find_tracks(self, target: str, cancel: threading.Event | None = None) -> list[Track]:
        """Tracks for a URL, or the top results for a search query."""
        is_url = target.startswith(("http://", "https://"))
        query = target if is_url else f"ytsearch{_SEARCH_RESULTS}:{target}"
        fields = "%(.{id,title,artist,channel,uploader,duration})j"
        # A watch URL inside a playlist means the playlist, hence --yes-playlist.
        out = run(["--yes-playlist", "--flat-playlist", "--print", fields, "--", query], cancel, timeout=180.0)
        entries = (json.loads(line) for line in out.splitlines() if line.startswith("{"))
        return [t for t in map(_track, entries) if t]

    def stream_url(self, track: Track, cancel: threading.Event | None = None) -> str:
        """Direct URL of a track's audio. Valid for a few hours."""
        out = run(["--format", _FORMAT, "--print", "urls", "--", track.web_url], cancel).split()
        if not out:
            raise FetchError("no audio stream found")
        return out[0]

    def fetch(self, track: Track, cancel: threading.Event | None = None) -> Path:
        """Download a track into the cache, or return it if already there."""
        with self._lock:
            lock = self._fetching.setdefault(track.id, threading.Lock())
        with _holding(lock, cancel):  # a second request for the same track waits for the first
            if found := self.cache.get(track.id):
                return found
            if track.duration_sec > MAX_CACHED_SECONDS:
                raise FetchError("too long to download")
            with tempfile.TemporaryDirectory(dir=self.cache.staging) as tmp:
                run(
                    ["--format", _FORMAT, "--max-filesize", _MAX_FILESIZE, "--match-filters", "!is_live",
                     "--output", f"{tmp}/audio.%(ext)s", "--", track.web_url],
                    cancel, timeout=600.0,
                )  # fmt: skip
                done = [p for p in Path(tmp).iterdir() if p.suffix != ".part"]
                if not done:  # refused by a filter above, which yt-dlp does not call an error
                    raise FetchError("not downloadable")
                return self.cache.put(track.id, done[0])

    def save(self, track: Track, directory: Path, cancel: threading.Event | None = None) -> Path:
        """Save a tagged copy of a track into ``directory`` without re-encoding it."""
        with self.cache.pinned(track.id):
            return self._save(track, directory, cancel)

    def _save(self, track: Track, directory: Path, cancel: threading.Event | None) -> Path:
        source = self.fetch(track, cancel)
        suffix = ".opus" if source.suffix in (".webm", ".opus") else source.suffix
        directory.mkdir(parents=True, exist_ok=True)
        tags = {"title": track.title, "artist": track.artist or "", "comment": track.web_url}
        with _holding(self._saving, cancel):
            dest = directory / f"{safe_filename(track.display_title())}{suffix}"
            if dest.exists():
                if _came_from(dest, track):
                    return dest
                # A different track of the same name.
                dest = dest.with_name(f"{safe_filename(track.display_title())} [{safe_filename(track.id)}]{suffix}")
                if dest.exists():
                    return dest
            # In its own directory, so that it can't be mistaken for a finished file.
            with tempfile.TemporaryDirectory(dir=directory, prefix=".ytstr-") as tmp:
                partial = Path(tmp) / f"audio{suffix}"
                metadata = [x for k, v in tags.items() for x in ("-metadata", f"{k}={v}")]
                ffmpeg("-i", source, "-map", "0:a:0", "-c", "copy", *metadata, partial, timeout=120.0)
                os.replace(partial, dest)
        return dest


def _came_from(path: Path, track: Track) -> bool:
    """Whether a file was saved from this very track."""
    try:
        return probe_tag(path, "comment") == track.web_url
    except FFmpegError:
        return False
