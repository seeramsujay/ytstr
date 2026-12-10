"""Plain terminal playback."""

import contextlib
import os
import threading

import pytest

from ytstr.playback.player import Snapshot, Status
from ytstr.ui import console


class FakePlayer:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls = []

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


@pytest.fixture
def pipes():
    made = [os.pipe(), os.pipe()]
    yield made
    for fd in (fd for pair in made for fd in pair):
        with contextlib.suppress(OSError):
            os.close(fd)


def run(player, wake_r):
    result = []
    thread = threading.Thread(target=lambda: result.append(console._loop(player, wake_r)), daemon=True)
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive(), "should have finished"
    return result[0]


@pytest.fixture
def type_keys(pipes, monkeypatch):
    """Type into the console, one read at a time, then press q."""
    (wake_r, _), (keys_r, keys_w) = pipes

    @contextlib.contextmanager
    def keyboard():
        yield keys_r

    monkeypatch.setattr(console, "_raw_input", keyboard)

    def go(*chunks, pause=0.0):
        player = FakePlayer(Snapshot(status=Status.LOADING))

        def typist():
            for chunk in chunks:
                os.write(keys_w, chunk.encode())
                threading.Event().wait(pause or 0.01)
            os.write(keys_w, b"q")

        threading.Thread(target=typist, daemon=True).start()
        assert run(player, wake_r) == 0
        return player.calls

    return go


def test_keys(type_keys):
    assert type_keys(" ", "n") == [("toggle_pause",), ("next",)]


def test_arrow_key_split_between_reads(type_keys):
    assert type_keys("\x1b[", "D") == [("seek", -5)]
    assert type_keys("\x1b", "[C") == [("seek", 5)]


def test_escape_on_its_own_does_not_swallow_the_next_key(type_keys):
    assert type_keys("\x1b", "n", pause=0.2) == [("next",)]
    assert type_keys("\x1b", "[", pause=0.2) == [("seek", -10)]


def test_mpv_dying_before_playback_was_seen_ends_the_program(pipes, monkeypatch):
    (wake_r, wake_w), _ = pipes

    @contextlib.contextmanager
    def no_keyboard():
        yield None

    monkeypatch.setattr(console, "_raw_input", no_keyboard)
    os.write(wake_w, b"x")
    assert run(FakePlayer(Snapshot(status=Status.IDLE, error="mpv exited unexpectedly")), wake_r) == 1


def test_wake_pipe_is_closed_after_a_failure():
    with pytest.raises(RuntimeError), console._wake_pipe() as (wake_r, _):
        raise RuntimeError
    with pytest.raises(OSError):
        os.fstat(wake_r)
