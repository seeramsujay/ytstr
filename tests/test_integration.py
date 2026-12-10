"""The real player driving real mpv and ffmpeg, with no network and no sound card."""

import os
import shutil
import subprocess
import time

import pytest

from ytstr.core.types import PlaybackMode, Track
from ytstr.media.cache import AudioCache
from ytstr.media.ytdlp import Downloader, FetchError
from ytstr.playback.mpv import Mpv
from ytstr.playback.player import Player, Status

pytestmark = pytest.mark.skipif(
    not (shutil.which("mpv") and shutil.which("ffmpeg")), reason="mpv and ffmpeg are not installed"
)

SECONDS = 20.0


@pytest.fixture(autouse=True)
def silent_mpv(tmp_path, monkeypatch):
    home = tmp_path / "mpv"
    home.mkdir()
    # Deliberately hostile settings a user might plausibly have.
    (home / "mpv.conf").write_text("ao=null\nloop-file=inf\npause=yes\nkeep-open=yes\nshuffle=yes\n")
    monkeypatch.setenv("MPV_HOME", str(home))


class OfflineDownloader(Downloader):
    def stream_url(self, track, cancel=None):
        raise FetchError("offline")


@pytest.fixture
def setup(tmp_path):
    cache = AudioCache(tmp_path / "cache")
    tracks = []
    # A name full of characters that mean something to mpv's EDL parser or to ffmpeg.
    for i, name in enumerate(["plain", "a;b,c%3%d", "ünïcode-曲"]):
        path = cache.dir / f"{name}.opus"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"anoisesrc=a=0.2:c=pink:seed={i}:d={SECONDS}",
             "-ac", "2", "-b:a", "64k", path], check=True,
        )  # fmt: skip
        tracks.append(Track(id=name, title=name, duration_sec=SECONDS))
    return cache, tracks


def wait_for(check, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    pytest.fail("condition not reached")


@pytest.mark.parametrize("mode", [PlaybackMode.NO_MIX, PlaybackMode.LIGHT_MIX, PlaybackMode.AUTO_DJ])
def test_plays_a_whole_queue(setup, mode):
    cache, tracks = setup
    player = Player(OfflineDownloader(cache), cache, mode, crossfade=1.0, settle=0)
    try:
        player.play(tracks)
        for i in range(3):
            wait_for(lambda i=i: player.snapshot.index == i and player.snapshot.status is Status.PLAYING)
            if i < 2:
                wait_for(lambda: player._mpv.get("playlist-count") == 2)
            if mode.mixes and i > 0:
                assert player.snapshot.transition
            player._mpv.set("speed", 20)
            if i < 2:
                wait_for(lambda i=i: player.snapshot.index > i)
                player._mpv.set("speed", 1)
        wait_for(lambda: player.snapshot.status is Status.ENDED)
        assert not player.snapshot.error
    finally:
        player.close()
    assert not cache.staging.exists() or not list(cache.staging.iterdir())


def test_transport_controls(setup):
    cache, tracks = setup
    player = Player(OfflineDownloader(cache), cache, settle=0)
    try:
        player.play(tracks)
        wait_for(lambda: player.snapshot.status is Status.PLAYING)
        player.seek(10)
        wait_for(lambda: player.position()[0] > 9)
        player.toggle_pause()
        wait_for(lambda: player.snapshot.paused)
        player.adjust_volume(-30)
        player.next()
        wait_for(lambda: player.snapshot.index == 1 and player.snapshot.status is Status.PLAYING)
        assert not player.snapshot.paused, "a new track should start playing"
        assert player._mpv.get("volume") == 70, "volume must survive a track change"
    finally:
        player.close()


def test_unplayable_file_is_discarded_and_skipped(setup):
    cache, tracks = setup
    (cache.dir / "plain.opus").write_bytes(b"garbage" * 1000)
    player = Player(OfflineDownloader(cache), cache, settle=0)
    try:
        player.play(tracks)
        wait_for(lambda: player.snapshot.index == 1 and player.snapshot.status is Status.PLAYING)
        assert cache.get("plain") is None
    finally:
        player.close()


def test_mpv_exits_with_us():
    mpv = Mpv(lambda ev: None)
    assert mpv.get("idle-active") is True
    pid = mpv.pid
    mpv.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert mpv.get("volume") is None  # and using it afterwards is harmless


def test_mpv_exits_if_we_are_killed():
    code = (
        "import sys, time; from ytstr.playback.mpv import Mpv;"
        "m = Mpv(lambda e: None); m.get('volume'); print(m.pid, flush=True); time.sleep(60)"
    )
    env = {**os.environ, "PYTHONPATH": "src"}
    child = subprocess.Popen(["python3", "-c", code], stdout=subprocess.PIPE, env=env, text=True)
    pid = int(child.stdout.readline())
    child.kill()
    child.wait()

    def gone():
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True

    if os.path.isdir("/proc"):
        wait_for(gone)
