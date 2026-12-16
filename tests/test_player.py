"""Queue, prefetch and mixing logic, against a scripted mpv."""

import threading
import time

import pytest

from ytstr.audio.mix import Mix
from ytstr.core.types import PlaybackMode, Track, TransitionType
from ytstr.media.cache import AudioCache
from ytstr.media.ytdlp import Cancelled, FetchError
from ytstr.playback import player as player_module
from ytstr.playback.player import Player, Status

TRACKS = [Track(id=f"t{i}", title=f"Song {i}", duration_sec=180.0) for i in range(5)]


class FakeMpv:
    def __init__(self, on_event, ipc_socket=None):
        self.emit = on_event
        self.props = {"time-pos": 10.0, "duration": 180.0, "end": "none"}
        self.playlist = []  # [(id, url)], playing entry first
        self.commands = []
        self.last_id = 0
        self.closed = False

    def observe(self, prop, ident): ...

    def get(self, prop, default=None):
        return self.props.get(prop, default)

    def set(self, prop, value):
        self.props[prop] = value
        return True

    def command(self, *args):
        self.commands.append(args)
        if args[0] == "stop":
            self.playlist.clear()
        elif args[0] == "playlist-clear":
            del self.playlist[1:]
        return True

    def load(self, url, flags):
        self.last_id += 1
        if flags == "replace":
            self.playlist = []
        self.playlist.append((self.last_id, url))
        if len(self.playlist) == 1:
            self.emit({"event": "start-file", "playlist_entry_id": self.last_id})
            self.emit({"event": "playback-restart"})
        return self.last_id

    def end_track(self, reason="eof", **extra):
        ended, _ = self.playlist.pop(0)
        self.emit({"event": "end-file", "playlist_entry_id": ended, "reason": reason, **extra})
        if self.playlist:
            self.emit({"event": "start-file", "playlist_entry_id": self.playlist[0][0]})
            self.emit({"event": "playback-restart"})

    def close(self):
        self.closed = True


class FakeDownloader:
    def __init__(self, cache):
        self.cache = cache
        self.calls = []
        self.broken = set()
        self.hang = set()
        self.cancelled = []

    def _do(self, what, track, cancel):
        self.calls.append((what, track.id))
        if (what, track.id) in self.hang:
            if cancel.wait(5):
                self.cancelled.append((what, track.id))
            raise Cancelled("cancelled")
        if (what, track.id) in self.broken:
            raise FetchError("broken")

    def stream_url(self, track, cancel=None):
        self._do("url", track, cancel)
        return f"https://media/{track.id}"

    def fetch(self, track, cancel=None):
        if found := self.cache.get(track.id):
            return found
        self._do("file", track, cancel)
        path = self.cache.staging / f"{track.id}.opus"
        path.write_bytes(b"x" * 2048)
        return self.cache.put(track.id, path)

    def save(self, track, directory, cancel=None):
        self._do("save", track, cancel)


def wait_for(check, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.005)
    pytest.fail("condition not reached")


class Rig:
    def __init__(self, tmp_path, mode, **kw):
        self.cache = AudioCache(tmp_path)
        self.dl = FakeDownloader(self.cache)
        made = []

        def factory(on_event, ipc_socket):
            made.append(FakeMpv(on_event))
            return made[0]

        kw.setdefault("settle", 0)
        self.player = Player(self.dl, self.cache, mode, mpv_factory=factory, **kw)
        self.mpv = made[0]

    @property
    def snap(self):
        return self.player.snapshot

    def sync(self):
        done = threading.Event()
        self.player._post(done.set)
        assert done.wait(3)

    def urls(self):
        return [u for _, u in self.mpv.playlist]

    def play(self, tracks=TRACKS, index=0):
        self.player.play(tracks, index)
        wait_for(lambda: self.snap.status is Status.PLAYING)

    def wait_queued(self):
        wait_for(lambda: len(self.mpv.playlist) == 2)
        self.sync()


@pytest.fixture
def rig(tmp_path):
    rigs = []

    def make(mode=PlaybackMode.NO_MIX, **kw):
        rigs.append(Rig(tmp_path, mode, **kw))
        return rigs[-1]

    yield make
    for r in rigs:
        for hung in list(r.dl.hang):
            r.dl.hang.discard(hung)
        r.player.close()
        assert r.mpv.closed


@pytest.fixture
def fake_render(monkeypatch):
    def render(a, b, light, fade, dest, cancel):
        dest.write_bytes(b"mix")
        return Mix(TransitionType.FADE if light else TransitionType.MELT, dest, 3.0, 177.0, 3.0)

    monkeypatch.setattr(player_module, "_render", render)


def test_streams_first_track_and_downloads_the_next(rig):
    r = rig()
    r.play()
    r.wait_queued()
    assert r.urls()[0] == "https://media/t0"
    assert r.urls()[1].endswith("t1.opus")
    assert ("file", "t0") not in r.dl.calls, "must not download what it is already streaming"


def test_stream_mode_never_writes_to_disk(rig):
    r = rig(PlaybackMode.STREAM)
    r.play()
    r.wait_queued()
    r.mpv.end_track()
    wait_for(lambda: r.snap.index == 1)
    r.wait_queued()
    assert not [c for c in r.dl.calls if c[0] == "file"]


def test_plays_the_whole_queue_then_ends(rig):
    r = rig()
    r.play(TRACKS[:3])
    for i in (1, 2):
        r.wait_queued()
        r.mpv.end_track()
        wait_for(lambda i=i: r.snap.index == i)
        r.sync()
    r.mpv.end_track()
    wait_for(lambda: r.snap.status is Status.ENDED)


def test_track_ending_before_the_next_is_ready_still_continues(rig):
    r = rig()
    r.dl.hang.add(("file", "t1"))
    r.play()
    wait_for(lambda: ("file", "t1") in r.dl.calls)
    r.mpv.end_track()
    wait_for(lambda: r.snap.index == 1 and r.snap.status is Status.PLAYING)
    assert r.urls()[0] == "https://media/t1"


def test_skipping_cancels_downloads_no_longer_needed(rig):
    r = rig()
    r.dl.hang.add(("file", "t1"))
    r.play()
    wait_for(lambda: ("file", "t1") in r.dl.calls)
    r.player.jump(3, "t3")
    wait_for(lambda: r.dl.cancelled == [("file", "t1")])


def test_rapid_skipping_does_not_prefetch(rig):
    r = rig(settle=60)
    for i in range(4):
        r.play(index=i)
    r.sync()
    assert not [c for c in r.dl.calls if c[0] == "file"]


def test_unplayable_tracks_are_skipped(rig):
    r = rig()
    r.dl.broken |= {("url", "t0"), ("file", "t0")}
    r.play()
    wait_for(lambda: r.snap.index == 1)


def test_gives_up_when_everything_fails(rig):
    r = rig()
    r.dl.broken |= {(k, t.id) for k in ("url", "file") for t in TRACKS}
    r.player.play(TRACKS)
    wait_for(lambda: r.snap.status is Status.ENDED)
    assert r.snap.error


def test_playback_error_gets_one_retry_with_a_fresh_url(rig):
    r = rig(PlaybackMode.STREAM)
    r.play(TRACKS[:1])
    r.mpv.end_track("error", file_error="loading failed")
    wait_for(lambda: r.dl.calls.count(("url", "t0")) == 2)
    wait_for(lambda: r.snap.status is Status.PLAYING)
    r.mpv.end_track("error", file_error="loading failed")
    wait_for(lambda: r.snap.status is Status.ENDED)
    assert "loading failed" in r.snap.error


def test_mixing_queues_a_transition_and_cuts_the_current_track(rig, fake_render):
    r = rig(PlaybackMode.AUTO_DJ)
    r.play()
    r.wait_queued()
    assert r.urls()[1].startswith("edl://")
    assert float(r.mpv.props["end"]) == 177.0
    assert r.snap.transition == ""

    r.mpv.end_track()
    wait_for(lambda: r.snap.index == 1)
    assert r.snap.transition == "melt"
    r.wait_queued()
    # Track 1 is on an entry that starts with a 3 s mix and skips the file's first 3 s.
    assert float(r.mpv.props["end"]) == 177.0


def test_mix_arriving_too_late_is_not_used(rig, fake_render):
    r = rig(PlaybackMode.LIGHT_MIX)
    r.mpv.props["time-pos"] = 176.8
    r.play()
    r.wait_queued()
    assert r.urls()[1].endswith("t1.opus")
    assert r.mpv.props["end"] == "none"
    assert not list(r.cache.staging.glob("mix-*"))


def test_failed_mix_falls_back_to_a_plain_change(rig, monkeypatch):
    def render(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(player_module, "_render", render)
    r = rig(PlaybackMode.AUTO_DJ)
    r.play()
    r.wait_queued()
    assert r.urls()[1].endswith("t1.opus")


def test_long_tracks_are_never_downloaded(rig, fake_render):
    r = rig(PlaybackMode.AUTO_DJ)
    long = Track(id="long", title="8 hour mix", duration_sec=8 * 3600)
    r.play([TRACKS[0], long])
    r.wait_queued()
    assert r.urls()[1] == "https://media/long"
    assert ("file", "long") not in r.dl.calls


def test_switching_mode_replaces_the_queued_entry(rig, fake_render):
    r = rig(PlaybackMode.AUTO_DJ)
    r.play()
    r.wait_queued()
    r.player.set_mode(PlaybackMode.NO_MIX)
    wait_for(lambda: len(r.mpv.playlist) == 2 and r.urls()[1].endswith("t1.opus"))
    assert r.mpv.props["end"] == "none"
    assert len(list(r.cache.staging.glob("mix-*"))) == 0


def test_mix_files_do_not_accumulate(rig, fake_render):
    r = rig(PlaybackMode.AUTO_DJ)
    r.play()
    for i in range(1, 4):
        r.wait_queued()
        r.mpv.end_track()
        wait_for(lambda i=i: r.snap.index == i)
        r.sync()
    r.wait_queued()
    assert len(list(r.cache.staging.glob("mix-*"))) <= 2


@pytest.mark.parametrize(
    ("at", "removed", "index_after", "current_after"),
    [(2, 0, 1, "t2"), (2, 3, 2, "t2"), (2, 4, 2, "t2"), (2, 2, 2, "t3")],
)
def test_remove_keeps_the_right_track_playing(rig, at, removed, index_after, current_after):
    r = rig()
    r.play(index=at)
    r.wait_queued()
    r.player.remove(removed, TRACKS[removed].id)
    r.sync()
    wait_for(lambda: r.snap.status is Status.PLAYING)
    assert r.snap.index == index_after
    assert r.snap.current.id == current_after
    assert len(r.snap.tracks) == 4
    wait_for(lambda: len(r.mpv.playlist) == 2 or r.snap.upcoming is None)


def test_remove_ignores_a_stale_index(rig):
    r = rig()
    r.play()
    r.player.remove(1, "something-else")
    r.sync()
    assert len(r.snap.tracks) == 5


def test_removing_the_last_track_while_it_plays(rig):
    r = rig()
    r.play(TRACKS[:1])
    r.player.remove(0, "t0")
    wait_for(lambda: r.snap.status is Status.ENDED)
    assert r.snap.tracks == ()


def test_append_skips_duplicates_and_queues(rig):
    r = rig()
    r.play(TRACKS[:1])
    r.player.append([TRACKS[0], TRACKS[1], TRACKS[1]])
    r.wait_queued()
    assert [t.id for t in r.snap.tracks] == ["t0", "t1"]


def test_prev_restarts_then_goes_back(rig):
    r = rig()
    r.play(index=2)
    r.player.prev()
    r.sync()
    assert r.mpv.commands[-1] == ("seek", 0, "absolute")
    assert r.snap.index == 2
    r.mpv.props["time-pos"] = 1.0
    r.player.prev()
    wait_for(lambda: r.snap.index == 1)


def test_entry_dropped_as_it_started_still_advances(rig):
    r = rig()
    r.play()
    r.wait_queued()
    queued = r.mpv.playlist[1][0]
    r.player.set_mode(PlaybackMode.STREAM)  # drops the queued entry...
    r.sync()
    r.mpv.emit({"event": "start-file", "playlist_entry_id": queued})  # ...but mpv was already on it
    wait_for(lambda: r.snap.index == 1 and r.snap.status is Status.PLAYING)


def test_mpv_dying_is_reported(rig):
    r = rig()
    r.play()
    r.mpv.emit({"event": "disconnected"})
    wait_for(lambda: r.snap.status is Status.IDLE)
    assert "mpv" in r.snap.error


def test_close_is_prompt_with_work_in_flight(rig):
    r = rig()
    r.dl.hang |= {("url", "t0")}
    r.player.play(TRACKS)
    wait_for(lambda: r.dl.calls)
    start = time.monotonic()
    r.player.close()
    assert time.monotonic() - start < 1.0


def test_positions_are_converted_when_a_mix_uses_more_or_less_than_it_lasts(rig, monkeypatch):
    def render(a, b, light, fade, dest, cancel):  # as a tape stop: 3 s long, from 2 s of each track
        dest.write_bytes(b"mix")
        return Mix(TransitionType.TAPE_STOP, dest, 3.0, 178.0, 2.0)

    monkeypatch.setattr(player_module, "_render", render)
    r = rig(PlaybackMode.AUTO_DJ)
    r.play()
    r.wait_queued()
    assert float(r.mpv.props["end"]) == 178.0
    r.mpv.end_track()
    wait_for(lambda: r.snap.index == 1)
    r.wait_queued()
    assert float(r.mpv.props["end"]) == 179.0  # 1 s later, the mix being 1 s longer than what it replaces


def test_removing_an_earlier_track_does_not_stop_prefetching(rig):
    r = rig(settle=0.3)
    r.play(index=2)
    r.player.remove(0, "t0")
    r.wait_queued()
    assert r.urls()[1].endswith("t3.opus")


def test_jump_ignores_a_stale_index(rig):
    r = rig()
    r.play()
    r.player.jump(2, "t1")
    r.sync()
    assert r.snap.index == 0


def test_append_for_a_replaced_queue_is_dropped(rig):
    r = rig()
    r.play(TRACKS[:1])
    session = r.snap.session
    r.play(TRACKS[1:2])
    r.player.append(TRACKS[2:], session)
    r.sync()
    assert r.snap.tracks == (TRACKS[1],)
    r.player.stop()
    r.sync()
    r.player.append(TRACKS[2:], r.snap.session - 1)
    r.sync()
    assert r.snap.tracks == ()


def test_append_after_the_queue_ran_out_carries_on(rig):
    r = rig()
    r.play(TRACKS[:1])
    r.mpv.end_track()
    wait_for(lambda: r.snap.status is Status.ENDED)
    r.player.append(TRACKS[:1])  # nothing new
    r.sync()
    assert r.snap.status is Status.ENDED
    r.player.append(TRACKS[1:3], r.snap.session)
    wait_for(lambda: r.snap.index == 1 and r.snap.status is Status.PLAYING)


def test_append_does_not_resume_after_giving_up(rig):
    r = rig()
    r.dl.broken |= {(k, t.id) for k in ("url", "file") for t in TRACKS}
    r.player.play(TRACKS[:2])
    wait_for(lambda: r.snap.status is Status.ENDED)
    r.player.append(TRACKS[2:])
    r.sync()
    assert r.snap.status is Status.ENDED


def test_cycling_the_mode_twice_quickly(rig):
    r = rig()
    r.player.cycle_mode()
    r.player.cycle_mode()
    r.sync()
    wait_for(lambda: r.snap.mode is PlaybackMode.STREAM)


def test_position_never_waits_for_mpv(rig):
    r = rig()
    r.play()
    r.sync()
    r.player.position()
    r.sync()
    real, held = r.mpv.get, threading.Event()
    r.mpv.get = lambda *args: held.wait(5) and real(*args)
    start = time.monotonic()
    for _ in range(3):
        elapsed, total = r.player.position()
    assert time.monotonic() - start < 0.5
    assert elapsed == pytest.approx(10.0, abs=0.5)
    assert total == 180.0
    held.set()


def test_cancelled_mix_stops_between_steps(monkeypatch, tmp_path):
    cancel = threading.Event()
    monkeypatch.setattr(player_module, "probe_duration", lambda path: cancel.set() or 100.0)
    with pytest.raises(Cancelled):
        player_module._render(tmp_path, tmp_path, False, 3.0, tmp_path / "x.wav", cancel)


def test_time_spent_paused_is_not_counted(rig, monkeypatch):
    now = 1000.0
    r = rig()
    r.play()
    monkeypatch.setattr(player_module.time, "monotonic", lambda: now)
    r.player._position_wanted = True  # no fresh readings
    r.player._position = (10.0, 180.0, now)
    for paused, seconds, expected in [(False, 2, 12), (True, 60, 12), (False, 3, 15)]:
        r.mpv.emit({"event": "property-change", "name": "pause", "data": paused})
        r.sync()
        r.sync()  # the first may return before the change is published
        assert r.snap.paused is paused
        now += seconds
        assert r.player.position()[0] == expected


def test_append_resumes_despite_an_earlier_unrelated_failure(rig):
    r = rig()
    r.dl.broken |= {("url", "t0"), ("file", "t0")}
    r.player.play(TRACKS[:2])
    wait_for(lambda: r.snap.index == 1 and r.snap.status is Status.PLAYING)
    assert r.snap.error
    r.mpv.end_track()
    wait_for(lambda: r.snap.status is Status.ENDED)
    r.player.append(TRACKS[2:])
    wait_for(lambda: r.snap.index == 2 and r.snap.status is Status.PLAYING)
