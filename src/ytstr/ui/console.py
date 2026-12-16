"""Plain terminal playback, for ``ytstr TARGET``."""

from __future__ import annotations

import contextlib
import os
import random
import re
import select
import signal
import sys
import termios
import time
import tty
from collections.abc import Callable, Iterator
from pathlib import Path

from ytstr.core.types import PlaybackMode
from ytstr.media.cache import AudioCache
from ytstr.media.ytdlp import Downloader, FetchError
from ytstr.playback.player import Player, Snapshot, Status
from ytstr.ui import mediakeys
from ytstr.ui.terminal import error, info, print_banner, print_track_card, success

_ESC_TIMEOUT = 0.05  # an escape sequence's bytes arrive closer together than this
_PARTIAL = re.compile(r"\x1b(?:\[[0-9;]*|O)?\Z")
_KEY = re.compile(r"\x1b(?:\[|O)[0-9;]*[A-Za-z~]|.", re.DOTALL)


def split_keys(data: str) -> list[str]:
    """Split raw terminal input into key presses."""
    return _KEY.findall(data)


class KeyDecoder:
    """Splits terminal input that may arrive in pieces into key presses."""

    def __init__(self) -> None:
        self._partial = ""  # the start of an escape sequence
        self._expiry = 0.0

    def feed(self, data: str, now: float) -> list[str]:
        data = self._partial + data
        complete = _PARTIAL.sub("", data)
        self._partial = data[len(complete) :]
        self._expiry = now + _ESC_TIMEOUT
        return split_keys(complete)

    def timeout(self, now: float) -> float | None:
        """How long to wait for the rest of an escape sequence, if one has started."""
        return max(0.0, self._expiry - now) if self._partial else None

    def expire(self, now: float) -> None:
        """Nothing more has arrived. After a while, that means it was the Esc key, which does nothing."""
        if now >= self._expiry:
            self._partial = ""


def key_bindings(player: Player) -> dict[str, Callable[[], None]]:
    groups: list[tuple[tuple[str, ...], Callable[[], None]]] = [
        ((" ",), player.toggle_pause),
        ((">", ".", "n"), player.next),
        (("<", ",", "p"), player.prev),
        (("\x1b[C", "\x1bOC"), lambda: player.seek(5)),
        (("\x1b[D", "\x1bOD"), lambda: player.seek(-5)),
        (("]", "l"), lambda: player.seek(10)),
        (("[", "h"), lambda: player.seek(-10)),
        (("9", "-"), lambda: player.adjust_volume(-5)),
        (("0", "+", "="), lambda: player.adjust_volume(5)),
    ]
    return {key: action for keys, action in groups for key in keys}


@contextlib.contextmanager
def _raw_input() -> Iterator[int | None]:
    """Read keys unbuffered and unechoed. Yields a descriptor, or None without a terminal."""
    if not sys.stdin.isatty():
        yield None
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield fd
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def play(target: str, mode: PlaybackMode, *, shuffle: bool, save_dir: Path | None, ipc_socket: str | None) -> int:
    signal.signal(signal.SIGTERM, _interrupt)
    cache = AudioCache()
    try:
        downloader = Downloader(cache)
        info("Looking up tracks...")
        try:
            tracks = downloader.find_tracks(target)
        except FetchError as e:
            error(str(e))
            return 1
        if not tracks:
            error("Nothing found.")
            return 1
        success(f"Found {len(tracks)} tracks")
        if shuffle:
            random.shuffle(tracks)
        print_banner(mode, save_dir)

        with _wake_pipe() as (wake_r, wake):
            player = Player(downloader, cache, mode, save_dir=save_dir, ipc_socket=ipc_socket, on_change=wake)
            stop_keys = None
            try:
                stop_keys = mediakeys.listen(player)
                player.play(tracks)
                return _loop(player, wake_r)
            except KeyboardInterrupt:
                return 0
            finally:
                if stop_keys:
                    stop_keys()
                player.close()
                success("Playback stopped.")
    finally:
        cache.close()


@contextlib.contextmanager
def _wake_pipe() -> Iterator[tuple[int, Callable[[Snapshot], None]]]:
    """A descriptor to wait on, and a function that wakes whoever is waiting."""
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)

    def wake(_: Snapshot) -> None:
        with contextlib.suppress(OSError):  # full means a wake-up is already due
            os.write(wake_w, b"x")

    try:
        yield wake_r, wake
    finally:
        os.close(wake_r)
        os.close(wake_w)


def _loop(player: Player, wake_r: int) -> int:
    keys = key_bindings(player)
    shown: tuple[str, int] | None = None
    last_error = ""
    started = False
    decoder = KeyDecoder()
    with _raw_input() as keyboard:
        sources = [wake_r] if keyboard is None else [wake_r, keyboard]
        while True:
            ready, _, _ = select.select(sources, [], [], decoder.timeout(time.monotonic()))
            if wake_r in ready:
                os.read(wake_r, 4096)
            if keyboard in ready:
                data = os.read(keyboard, 256)
                if not data:
                    return 0
                for key in decoder.feed(data.decode("utf-8", "replace"), time.monotonic()):
                    if key in "qQ":
                        return 0
                    if action := keys.get(key):
                        action()
            else:
                decoder.expire(time.monotonic())

            snap = player.snapshot
            started = started or snap.status is not Status.IDLE
            if snap.error and snap.error != last_error:
                error(snap.error)
            last_error = snap.error
            # Idle with an error: mpv died, perhaps before we saw it start.
            if snap.status is Status.ENDED or (snap.status is Status.IDLE and (started or snap.error)):
                return 1 if snap.error else 0
            if snap.status is Status.PLAYING and snap.current:
                now = (snap.current.id, snap.index)
                if now != shown:
                    shown = now
                    print_track_card(snap)
