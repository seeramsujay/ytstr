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


def test_keys(pipes, monkeypatch):
    (wake_r, _), (keys_r, keys_w) = pipes

    @contextlib.contextmanager
    def keyboard():
        yield keys_r

    monkeypatch.setattr(console, "_raw_input", keyboard)
    os.write(keys_w, b" n\x1b[D\x1bOCq")
    player = FakePlayer(Snapshot(status=Status.LOADING))
    assert run(player, wake_r) == 0
    assert player.calls == [("toggle_pause",), ("next",), ("seek", -5), ("seek", 5)]


@pytest.mark.parametrize("chunks", [["\x1b[D"], ["\x1b[", "D"], ["\x1b", "[D"], ["\x1b", "[", "D"]])
def test_arrow_key_split_between_reads(chunks):
    decoder = console.KeyDecoder()
    assert [key for chunk in chunks for key in decoder.feed(chunk, now=0.0)] == ["\x1b[D"]
    assert decoder.timeout(0.0) is None


def test_escape_on_its_own_does_not_swallow_the_next_key():
    decoder = console.KeyDecoder()
    assert decoder.feed("\x1b", now=0.0) == []
    decoder.expire(now=0.04)  # woken early, by something other than a key
    assert decoder.timeout(now=0.04) == pytest.approx(0.01), "which must not prolong the wait"
    decoder.expire(now=0.05)
    assert decoder.timeout(now=0.05) is None
    assert decoder.feed("[", now=0.07) == ["["]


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
