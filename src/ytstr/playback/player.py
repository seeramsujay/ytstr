"""The player: one queue, one mpv, every playback mode.

mpv plays tracks straight from their files or URLs. The player keeps exactly
one upcoming entry queued in mpv, so track changes are gapless. In the mixing
modes that entry begins with a rendered transition, and the current track is
told to end where the transition takes over:

    mpv entry 1                  mpv entry 2
    [ track A ......... |end]    [ A->B mix | track B ............ ]

All state belongs to one thread, which runs callables from an inbox. UI calls,
mpv events and background results all arrive that way, so there are no locks
and nothing polls. After each change `_pump` looks at where things stand and
starts whatever is missing.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from queue import SimpleQueue
from typing import Any

from ytstr.audio.analysis import WINDOW_S, analyze, choose_transition
from ytstr.audio.ffmpeg import probe_duration
from ytstr.audio.mix import Mix, render_mix
from ytstr.config import DEFAULT_CROSSFADE_SEC
from ytstr.core.types import PlaybackMode, Track, TransitionType
from ytstr.media.cache import AudioCache
from ytstr.media.ytdlp import MAX_CACHED_SECONDS, Cancelled, Downloader
from ytstr.playback.mpv import Mpv, edl

logger = logging.getLogger(__name__)

_WINDOW = 3  # the current track and the two after it
_URL_LIFETIME = 3 * 3600
_MAX_FAILURES = 4  # tracks in a row that may fail before giving up
_RESTART_AFTER = 3.0  # "previous" restarts the track once it is this far in


class Status(Enum):
    IDLE = "idle"
    LOADING = "loading"
    PLAYING = "playing"
    ENDED = "ended"


@dataclass(frozen=True)
class Snapshot:
    """An immutable view of the player for UIs to draw."""

    tracks: tuple[Track, ...] = ()
    index: int = -1
    status: Status = Status.IDLE
    paused: bool = False
    mode: PlaybackMode = PlaybackMode.NO_MIX
    transition: str = ""  # how the current track was mixed in
    error: str = ""
    session: int = 0  # changes whenever the queue is replaced or cleared

    @property
    def current(self) -> Track | None:
        return self.tracks[self.index] if 0 <= self.index < len(self.tracks) else None

    @property
    def upcoming(self) -> Track | None:
        return self.tracks[self.index + 1] if 0 <= self.index + 1 < len(self.tracks) else None


@dataclass
class _Entry:
    """Something loaded in mpv's playlist."""

    id: int
    mix: Mix | None = None  # rendered transition at the start, if any

    def at(self, file_pos: float) -> float:
        """Where a position in the track's file falls on this entry's timeline."""
        return file_pos if self.mix is None else self.mix.length + file_pos - self.mix.in_start

    def discard(self) -> None:
        if self.mix is not None:
            self.mix.path.unlink(missing_ok=True)


class Player:
    """Plays a queue of tracks. Every public method returns immediately."""

    def __init__(
        self,
        downloader: Downloader,
        cache: AudioCache,
        mode: PlaybackMode = PlaybackMode.NO_MIX,
        *,
        crossfade: float = DEFAULT_CROSSFADE_SEC,
        save_dir: Path | None = None,
        ipc_socket: str | None = None,
        on_change: Callable[[Snapshot], None] = lambda snap: None,
        settle: float = 1.0,
        mpv_factory: Callable[..., Any] = Mpv,
    ):
        self._downloader = downloader
        self._cache = cache
        self._mode = mode
        self._crossfade = crossfade
        self._save_dir = save_dir
        self._on_change = on_change
        self._settle = settle

        self._tracks: list[Track] = []
        self._index = -1
        self._status = Status.IDLE
        self._paused = False
        self._error = ""

        self._current: _Entry | None = None
        self._next: _Entry | None = None
        self._dropped: _Entry | None = None  # last entry taken back out of mpv
        self._retried = False
        self._failures = 0
        self._gave_up = False  # whether the queue ended because its last tracks would not play
        self._settled = False
        self._visit = 0  # changes whenever we cut to a track
        self._session = 0
        self._timer: threading.Timer | None = None
        self._position = (0.0, 0.0, 0.0)  # elapsed, total, and when that was
        self._position_wanted = False

        self._urls: dict[str, tuple[str, float]] = {}
        self._mixes: dict[tuple[str, str, PlaybackMode], Mix] = {}
        self._mix_count = 0
        self._jobs: dict[tuple, threading.Event] = {}
        self._failed: set[tuple] = set()

        self.snapshot = Snapshot(mode=mode)
        self._inbox: SimpleQueue[Callable[[], None] | None] = SimpleQueue()
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ytstr-job")
        self._mpv = mpv_factory(lambda ev: self._post(self._on_mpv, ev), ipc_socket)
        self._mpv.observe("pause", 1)
        self._thread = threading.Thread(target=self._run, daemon=True, name="ytstr-player")
        self._thread.start()

    # -- Public API ------------------------------------------------------

    def play(self, tracks: Iterable[Track], index: int = 0) -> None:
        """Replace the queue and start playing."""
        self._post(self._do_play, list(tracks), index)

    def append(self, tracks: Iterable[Track], session: int | None = None) -> None:
        """Add tracks to the end of the queue, skipping any already in it.

        If ``session`` is given and the queue has been replaced since, they are
        dropped. If the queue has just run out, they start playing.
        """
        self._post(self._do_append, list(tracks), session)

    def remove(self, index: int, track_id: str) -> None:
        """Remove the track at ``index``, if it is still ``track_id``."""
        self._post(self._do_remove, index, track_id)

    def jump(self, index: int, track_id: str) -> None:
        """Play the track at ``index``, if it is still ``track_id``."""
        self._post(self._do_jump, index, track_id)

    def next(self) -> None:
        self._post(lambda: self._do_jump(self._index + 1))

    def prev(self) -> None:
        self._post(self._do_prev)

    def set_mode(self, mode: PlaybackMode) -> None:
        self._post(self._do_set_mode, mode)

    def cycle_mode(self) -> None:
        self._post(lambda: self._do_set_mode(self._mode.following()))

    def stop(self) -> None:
        self._post(self._do_stop)

    def toggle_pause(self) -> None:
        self._post(self._mpv.command, "cycle", "pause")

    def seek(self, seconds: float) -> None:
        self._post(self._mpv.command, "seek", seconds, "relative")

    def adjust_volume(self, delta: float) -> None:
        self._post(self._mpv.command, "add", "volume", delta)

    def position(self) -> tuple[float, float]:
        """(elapsed, total) seconds of the current track.

        Never waits for mpv: this is the last known position, moved on by the
        time since, and asks for a newer one to be ready for next time.
        """
        snap = self.snapshot
        if snap.status is not Status.PLAYING:
            return 0.0, 0.0
        if not self._position_wanted:
            self._position_wanted = True
            self._post(self._update_position)
        elapsed, total, when = self._position
        if when and not snap.paused:
            elapsed += time.monotonic() - when
        return (min(elapsed, total) if total else elapsed), total

    def close(self) -> None:
        """Stop everything. Safe to call more than once."""
        for cancel in list(self._jobs.values()):
            cancel.set()
        self._inbox.put(None)
        self._thread.join(timeout=5.0)
        if self._timer:
            self._timer.cancel()
        for cancel in list(self._jobs.values()):
            cancel.set()
        self._mpv.close()
        self._pool.shutdown(wait=True, cancel_futures=True)

    # -- Player thread ---------------------------------------------------

    def _post(self, fn: Callable[..., Any], *args: Any) -> None:
        self._inbox.put(lambda: fn(*args))

    def _run(self) -> None:
        while (fn := self._inbox.get()) is not None:
            try:
                fn()
            except Exception:
                logger.exception("player error")
            self._publish()

    def _publish(self) -> None:
        snap = Snapshot(
            tuple(self._tracks),
            self._index,
            self._status,
            self._paused,
            self._mode,
            self._current.mix.kind.value if self._current and self._current.mix else "",
            self._error,
            self._session,
        )
        if snap != self.snapshot:
            self.snapshot = snap
            self._on_change(snap)

    def _update_position(self) -> None:
        self._position_wanted = False
        elapsed, total = float(self._mpv.get("time-pos", 0.0)), float(self._mpv.get("duration", 0.0))
        self._position = (elapsed, total, time.monotonic() if total else 0.0)

    # -- Queue operations ------------------------------------------------

    def _do_play(self, tracks: list[Track], index: int) -> None:
        self._session += 1
        self._tracks = tracks
        self._failures = 0
        if tracks:
            self._goto(max(0, min(index, len(tracks) - 1)))
        else:
            self._do_stop()

    def _do_append(self, tracks: list[Track], session: int | None = None) -> None:
        if session is not None and session != self._session:
            return
        known = {t.id for t in self._tracks}
        for t in tracks:
            if t.id not in known:
                known.add(t.id)
                self._tracks.append(t)
        if self._status is Status.ENDED and not self._gave_up:
            self._do_jump(self._index + 1)  # they were wanted a moment ago
        self._pump()

    def _do_remove(self, index: int, track_id: str) -> None:
        if not (0 <= index < len(self._tracks)) or self._tracks[index].id != track_id:
            return
        if index == self._index + 1:
            self._drop_next()
        del self._tracks[index]
        if index < self._index:
            self._index -= 1
        elif index == self._index:
            if index < len(self._tracks):
                self._goto(index)
                return
            self._index -= 1
            self._finish_queue()
        self._pump()

    def _do_jump(self, index: int, track_id: str | None = None) -> None:
        if 0 <= index < len(self._tracks) and track_id in (None, self._tracks[index].id):
            self._failures = 0
            self._goto(index)

    def _do_prev(self) -> None:
        if self._index > 0 and self._mpv.get("time-pos", 0.0) <= _RESTART_AFTER:
            self._do_jump(self._index - 1)
        else:
            self._mpv.command("seek", 0, "absolute")

    def _do_set_mode(self, mode: PlaybackMode) -> None:
        self._mode = mode
        self._drop_next()
        self._pump()

    def _do_stop(self) -> None:
        self._unload()
        self._session += 1
        self._tracks, self._index, self._status = [], -1, Status.IDLE
        self._cancel_jobs(keep=set())

    # -- Moving between tracks -------------------------------------------

    def _goto(self, index: int) -> None:
        """Cut straight to a track."""
        self._unload()
        self._index = index
        self._status = Status.LOADING
        self._error = ""
        self._retried = self._gave_up = False
        track = self._tracks[index]
        self._failed -= {("url", track.id), ("file", track.id)}
        # Don't prefetch for tracks the user is only skipping past.
        self._visit += 1
        self._settled = self._settle <= 0
        if self._timer:
            self._timer.cancel()
        if not self._settled:
            self._timer = threading.Timer(self._settle, self._post, (self._on_settled, self._visit))
            self._timer.daemon = True
            self._timer.start()
        self._entered()

    def _on_settled(self, visit: int) -> None:
        if self._visit == visit:
            self._settled = True
            self._pump()

    def _advance(self, entry: _Entry) -> None:
        """mpv has moved on to the entry we queued."""
        if self._current:
            self._current.discard()
        self._current, self._next = entry, None
        self._index += 1
        self._status, self._error = Status.PLAYING, ""
        self._failures, self._retried = 0, False
        self._settled = True
        self._mpv.set("end", "none")
        self._mpv.command("playlist-clear")  # keeps the playing entry
        self._entered()

    def _entered(self) -> None:
        self._position = (0.0, 0.0, 0.0)
        track = self._tracks[self._index]
        self._mpv.set("force-media-title", track.display_title())
        if self._save_dir:
            directory = self._save_dir
            self._start(("save", track.id), lambda cancel: self._downloader.save(track, directory, cancel))
        self._pump()

    def _unload(self) -> None:
        self._drop_next()
        self._mpv.command("stop")
        if self._current:
            self._current.discard()
        self._current = None
        self._dropped = None

    def _drop_next(self) -> None:
        if self._next:
            self._mpv.command("playlist-clear")
            self._mpv.set("end", "none")
            self._next.discard()
            self._dropped, self._next = self._next, None
        for mix in self._mixes.values():
            mix.path.unlink(missing_ok=True)
        self._mixes.clear()

    def _finish_queue(self) -> None:
        self._unload()
        self._status = Status.ENDED

    def _track_over(self, error: str = "") -> None:
        """The current track stopped with nothing queued behind it."""
        track = self._tracks[self._index]
        if error and not self._retried:
            # A stale URL or bad file. Get a fresh one.
            self._retried = True
            self._status = Status.LOADING
            self._urls.pop(track.id, None)
            self._failed.discard(("url", track.id))
            self._unload()
            self._pump()
            return
        self._failures = self._failures + 1 if error else 0
        if self._index + 1 < len(self._tracks) and self._failures < _MAX_FAILURES:
            self._goto(self._index + 1)
        else:
            self._finish_queue()
            self._gave_up = bool(error)
        if error:
            self._error = f"{track.display_title()}: {error}"

    # -- mpv events ------------------------------------------------------

    def _on_mpv(self, ev: dict[str, Any]) -> None:
        name, entry_id = ev.get("event"), ev.get("playlist_entry_id")
        if name == "property-change" and ev.get("name") == "pause":
            elapsed, total, when = self._position
            if when:  # count time up to now at the old rate, and from now on at the new one
                now = time.monotonic()
                self._position = (elapsed if self._paused else elapsed + now - when, total, now)
            self._paused = bool(ev.get("data"))
        elif name == "start-file":
            if self._next and entry_id == self._next.id:
                self._advance(self._next)
            elif self._dropped and entry_id == self._dropped.id:
                # mpv reached this entry just before we took it out.
                self._track_over()
        elif name == "playback-restart" and self._status is Status.LOADING and self._current:
            self._status = Status.PLAYING
            self._failures = 0
        elif name == "end-file" and self._current and entry_id == self._current.id:
            failed = ev.get("reason") == "error"
            if failed:  # never keep a file that will not play
                self._cache.discard(self._tracks[self._index].id)
            if (failed or ev.get("reason") == "eof") and not self._next:
                self._track_over(str(ev.get("file_error") or "could not be played") if failed else "")
        elif name == "disconnected":
            self._current = self._next = None
            self._status = Status.IDLE
            self._error = "mpv exited unexpectedly"

    # -- Deciding what to do next ----------------------------------------

    def _pump(self) -> None:
        """Start whatever work the current state calls for. Idempotent."""
        if self._status not in (Status.LOADING, Status.PLAYING):
            return
        window = self._tracks[self._index : self._index + _WINDOW]
        ids = {t.id for t in window}
        wanted = {(kind, i) for kind in ("url", "file") for i in ids}
        self._cache.keep = frozenset(ids)
        wanted |= {("mix", a.id, b.id, self._mode) for a, b in zip(window, window[1:], strict=False)}
        self._cancel_jobs(keep=wanted)
        self._urls = {k: v for k, v in self._urls.items() if k in ids}

        current, upcoming = window[0], window[1:]
        if self._current is None:
            source = self._source(current)
            if source is None:
                if ("url", current.id) in self._failed:
                    self._track_over("could not be loaded")
                else:
                    self._start_url(current)
                return
            self._load(source)
        if not self._settled or not upcoming or self._current is None:
            return
        if self._next is None:
            self._prepare(current, upcoming[0])
        if self._next is not None and self._mode.mixes and len(upcoming) > 1:
            self._start_file(upcoming[1])  # so the mix after this one is never late

    def _source(self, track: Track) -> str | None:
        if path := self._cache.get(track.id):
            return str(path)
        url, when = self._urls.get(track.id, ("", 0.0))
        return url if url and time.monotonic() - when < _URL_LIFETIME else None

    def _load(self, source: str) -> None:
        self._mpv.set("end", "none")
        self._mpv.set("pause", False)
        entry_id = self._mpv.load(source, "replace")
        if entry_id is None:
            self._track_over("mpv refused it")
        else:
            self._current = _Entry(entry_id)

    def _prepare(self, current: Track, nxt: Track) -> None:
        """Queue the next track in mpv, or start the work needed to."""
        if self._mode.mixes and self._can_mix(current, nxt):
            a, b = self._start_file(current), self._start_file(nxt)
            if a and b:
                key = (current.id, nxt.id, self._mode)
                if mix := self._mixes.pop(key, None):
                    self._queue(mix, b)
                elif ("mix", *key) not in self._failed:
                    self._start_mix(key, a, b)
            if self._next is not None or self._pending(current, nxt):
                return
        if self._mode is not PlaybackMode.STREAM and self._start_file(nxt) is None and ("file", nxt.id) in self._jobs:
            return
        if source := self._source(nxt):
            entry_id = self._mpv.load(source, "append-play")
            self._next = _Entry(entry_id) if entry_id is not None else None
        else:
            self._start_url(nxt)

    def _can_mix(self, a: Track, b: Track) -> bool:
        failed = {("file", a.id), ("file", b.id), ("mix", a.id, b.id, self._mode)} & self._failed
        return not failed and max(a.duration_sec, b.duration_sec) <= MAX_CACHED_SECONDS

    def _pending(self, a: Track, b: Track) -> bool:
        return any(k in self._jobs for k in (("file", a.id), ("file", b.id), ("mix", a.id, b.id, self._mode)))

    def _queue(self, mix: Mix, in_file: Path) -> None:
        """Queue a transition and the track it leads into."""
        assert self._current
        end = self._current.at(mix.out_start)
        if self._mpv.get("time-pos", 0.0) < end - 0.5:
            url = edl((mix.path, 0.0, mix.length), (in_file, mix.in_start, None))
            entry_id = self._mpv.load(url, "append-play")
            if entry_id is not None:
                self._next = _Entry(entry_id, mix)
                self._mpv.set("end", f"{end:.6f}")
                return
        mix.path.unlink(missing_ok=True)  # too late to use it
        a, b = self._tracks[self._index], self._tracks[self._index + 1]
        self._failed.add(("mix", a.id, b.id, self._mode))

    # -- Background jobs -------------------------------------------------

    def _start_url(self, track: Track) -> None:
        self._start(("url", track.id), lambda cancel: self._downloader.stream_url(track, cancel))

    def _start_file(self, track: Track) -> Path | None:
        """The cached file for a track. If there isn't one, start fetching it."""
        path = self._cache.get(track.id)
        if path is None and track.duration_sec <= MAX_CACHED_SECONDS:
            self._start(("file", track.id), lambda cancel: self._downloader.fetch(track, cancel))
        return path

    def _start_mix(self, key: tuple[str, str, PlaybackMode], a: Path, b: Path) -> None:
        self._mix_count += 1
        dest = self._cache.staging / f"mix-{self._mix_count}.wav"
        light, fade = self._mode is PlaybackMode.LIGHT_MIX, self._crossfade
        self._start(("mix", *key), lambda cancel: _render(a, b, light, fade, dest, cancel))

    def _start(self, key: tuple, work: Callable[[threading.Event], Any]) -> None:
        if key in self._jobs or key in self._failed:
            return
        cancel = self._jobs[key] = threading.Event()

        def job() -> None:
            result, error = None, None
            try:
                if cancel.is_set():  # while waiting for a worker
                    raise Cancelled("cancelled")
                result = work(cancel)
            except Exception as e:
                error = e
            self._post(self._finished, key, cancel, result, error)

        self._pool.submit(job)

    def _finished(self, key: tuple, cancel: threading.Event, result: Any, error: Exception | None) -> None:
        if self._jobs.get(key) is not cancel:  # no longer wanted
            if isinstance(result, Mix):
                result.path.unlink(missing_ok=True)
            return
        del self._jobs[key]
        if error is not None:
            if not isinstance(error, Cancelled):
                logger.info("%s failed: %s", key, error)
                self._failed.add(key)
                if key[0] == "save":
                    self._error = f"Not saved: {error}"
        elif key[0] == "url":
            self._urls[key[1]] = (result, time.monotonic())
        elif key[0] == "mix":
            self._mixes[key[1:]] = result
        self._pump()

    def _cancel_jobs(self, keep: set[tuple]) -> None:
        for key in [k for k in self._jobs if k not in keep and k[0] != "save"]:
            self._jobs.pop(key).set()


def _render(a: Path, b: Path, light: bool, fade: float, dest: Path, cancel: threading.Event) -> Mix:
    def check() -> None:  # between steps, each of which takes a fraction of a second
        if cancel.is_set():
            raise Cancelled("cancelled")

    a_dur, b_dur = probe_duration(a), probe_duration(b)
    check()
    kind = TransitionType.FADE
    if not light:
        tail, head = analyze(a, a_dur - WINDOW_S), analyze(b, 0.0)
        kind = choose_transition(tail, head)
        check()
    try:
        return render_mix(kind, a, a_dur, b, b_dur, fade, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            dest.unlink(missing_ok=True)
        raise
