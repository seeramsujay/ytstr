"""The audio cache and the yt-dlp subprocess wrapper."""

import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ytstr.core.types import Track
from ytstr.media import ytdlp
from ytstr.media.cache import AudioCache, safe_filename
from ytstr.media.ytdlp import Cancelled, Downloader, FetchError


@pytest.fixture
def cache(tmp_path):
    return AudioCache(tmp_path / "cache", limit=10_000)


def add(cache, track_id, size=2000, age=0):
    staged = cache.staging / "audio.webm"
    staged.write_bytes(b"x" * size)
    path = cache.put(track_id, staged)
    os.utime(path, (time.time() - age,) * 2)
    return path


def test_display_title_names_the_artist_once():
    assert Track("x", "Voyager", "Daft Punk").display_title() == "Daft Punk - Voyager"
    assert Track("x", "Daft Punk - Voyager", "Daft Punk").display_title() == "Daft Punk - Voyager"
    assert Track("x", "Voyager").display_title() == "Voyager"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AC/DC: Back?", "ACDC Back"),
        ("   A \n  B ", "A B"),
        ("../../etc/passwd", "etcpasswd"),
        ("...", "untitled"),
        ("", "untitled"),
    ],
)
def test_safe_filename(name, expected):
    assert safe_filename(name) == expected


def test_safe_filename_fits_the_filesystem():
    assert len(safe_filename("曲" * 300).encode()) <= 200


def test_get_returns_what_was_put(cache):
    path = add(cache, "abc")
    assert cache.get("abc") == path
    assert cache.get("ab") is None
    assert cache.get("[a]*") is None


def test_truncated_files_are_not_used(cache):
    add(cache, "abc", size=10)
    assert cache.get("abc") is None


def test_trim_removes_least_recently_used_first(cache):
    cache.limit = 100_000
    for i in range(8):
        add(cache, f"t{i}", age=100 - i)
    cache.get("t0")  # now the most recently used
    cache.limit = 10_000  # room for five
    cache.trim(keep={"t1"})
    left = {p.stem for p in cache.dir.iterdir()}
    assert left == {"t0", "t1", "t5", "t6", "t7"}


def test_every_download_keeps_the_cache_within_its_limit(cache):
    cache.keep = frozenset({"t0"})
    for i in range(20):
        add(cache, f"t{i}", age=100 - i)
    left = {p.stem for p in cache.dir.iterdir()}
    assert left == {"t0", "t16", "t17", "t18", "t19"}


def test_close_removes_staging_but_keeps_audio(cache):
    add(cache, "abc")
    (cache.staging / "junk").write_text("x")
    cache.close()
    assert not cache.staging.exists()
    assert cache.get("abc")


def test_staging_left_by_killed_sessions_is_cleaned_up(tmp_path):
    old, recent = tmp_path / "staging-old", tmp_path / "staging-recent"
    old.mkdir()
    recent.mkdir()
    os.utime(old, (time.time() - 100_000,) * 2)
    AudioCache(tmp_path)
    assert not old.exists()
    assert recent.exists()


def test_staging_of_a_long_running_session_is_left_alone(tmp_path):
    running = AudioCache(tmp_path)
    os.utime(running.staging, (time.time() - 100_000,) * 2)
    AudioCache(tmp_path)
    assert running.staging.exists()


@pytest.fixture
def fake_ytdlp(monkeypatch):
    """Replace yt-dlp with a Python snippet that sees the same arguments."""

    def use(code):
        monkeypatch.setattr(ytdlp, "_command", lambda: [sys.executable, "-c", code])

    return use


def test_find_tracks_parses_results_and_ignores_noise(cache, fake_ytdlp):
    fake_ytdlp(
        "print('WARNING: noise');"
        'print(\'{"id": "a", "title": "Song", "channel": "Band", "duration": 61}\');'
        'print(\'{"id": "b", "title": null, "duration": "NA"}\');'
        'print(\'{"title": "no id"}\')'
    )
    assert Downloader(cache).find_tracks("query") == [
        Track("a", "Song", "Band", 61.0),
        Track("b", "Unknown Title", None, 0.0),
    ]


def test_search_text_is_never_taken_for_an_option(cache, fake_ytdlp):
    fake_ytdlp("import sys, json; print(json.dumps({'id': ' '.join(sys.argv[-2:])}))")
    assert Downloader(cache).find_tracks("--exec evil")[0].id == "-- ytsearch10:--exec evil"


def test_errors_carry_ytdlps_message(cache, fake_ytdlp):
    fake_ytdlp("import sys; print('ERROR: Video unavailable', file=sys.stderr); sys.exit(1)")
    with pytest.raises(FetchError, match="^Video unavailable$"):
        Downloader(cache).stream_url(Track("x"))


WRITE_OUTPUT = (
    "import sys; out = sys.argv[sys.argv.index('--output') + 1];"
    "open(out.replace('%(ext)s', 'webm'), 'wb').write(b'x' * 5000)"
)


def test_fetch_downloads_once(cache, fake_ytdlp):
    fake_ytdlp(WRITE_OUTPUT)
    downloader = Downloader(cache)
    path = downloader.fetch(Track("abc"))
    assert path == cache.get("abc")
    fake_ytdlp("raise SystemExit(1)")
    assert downloader.fetch(Track("abc")) == path
    assert list(cache.staging.iterdir()) == []


def test_fetch_refused_by_a_filter_is_an_error(cache, fake_ytdlp):
    fake_ytdlp("pass")
    with pytest.raises(FetchError, match="not downloadable"):
        Downloader(cache).fetch(Track("live"))


def test_cancelling_kills_the_whole_process_tree(cache, fake_ytdlp, tmp_path):
    pidfile = tmp_path / "pid"
    fake_ytdlp(
        "import subprocess, time;"
        "p = subprocess.Popen(['sleep', '60']);"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid));"
        "time.sleep(60)"
    )
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    start = time.monotonic()
    with pytest.raises(Cancelled):
        Downloader(cache).fetch(Track("abc"), cancel)
    assert time.monotonic() - start < 3
    time.sleep(0.2)
    state = subprocess.run(["ps", "-o", "stat=", "-p", pidfile.read_text()], capture_output=True, text=True).stdout
    assert state.strip() in ("", "Z")
    assert list(cache.staging.iterdir()) == []


def test_frozen_builds_run_themselves_as_the_worker(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert ytdlp._command()[:2] == [sys.executable, "--internal-yt-dlp"]


def test_waiting_for_another_download_can_be_cancelled(cache):
    downloader = Downloader(cache)
    downloader._fetching["abc"] = busy = threading.Lock()
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    with busy, pytest.raises(Cancelled):
        downloader.fetch(Track("abc"), cancel)


@pytest.fixture
def saver(cache, tmp_path):
    """Saves tracks that are already in the cache."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")

    def save(track, count=1):
        if not cache.get(track.id):
            path = cache.dir / f"{track.id}.webm"
            source = ["-f", "lavfi", "-i", "anoisesrc=d=1", "-c:a", "libopus"]
            subprocess.run(["ffmpeg", "-v", "error", *source, path], check=True)
        with ThreadPoolExecutor(count) as pool:
            return list(pool.map(lambda _: downloader.save(track, tmp_path / "out"), range(count)))

    downloader = Downloader(cache)
    return save


def test_saving_twice_makes_one_file(saver, tmp_path):
    saved = saver(Track("a", "Intro"), count=4)
    assert {p.name for p in saved} == {"Intro.opus"}
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["Intro.opus"]


def test_saving_different_tracks_of_the_same_name_keeps_both(saver, tmp_path):
    for track_id in ("a", "b", "b", "a"):
        saver(Track(track_id, "Intro"))
    assert {p.name for p in (tmp_path / "out").iterdir()} == {"Intro.opus", "Intro [b].opus"}


def test_a_track_being_read_is_not_evicted(cache):
    with cache.pinned("t0"), cache.pinned("t0"):
        for i in range(20):
            add(cache, f"t{i}", age=100 - i)
        assert cache.get("t0")
    os.utime(cache.get("t0"), (0, 0))  # the oldest again
    add(cache, "more")
    assert cache.get("t0") is None
