"""The interactive interface, with a fake screen and player."""

import curses
import time

import pytest

from ytstr.core.types import PlaybackMode, Playlist, Section, Track
from ytstr.playback.player import Snapshot, Status
from ytstr.ui import tui as tui_module
from ytstr.ui.text import width
from ytstr.ui.tui import TUI, Header, Tab, View
from ytstr.ytm.client import YouTubeMusicError

SONGS = [Track(id=f"t{i}", title=f"Song {i}", duration_sec=200) for i in range(12)]


class FakeScreen:
    def __init__(self, rows=30, cols=100):
        self.rows, self.cols = rows, cols
        self.lines = {}

    def getmaxyx(self):
        return self.rows, self.cols

    def erase(self):
        self.lines = {}

    def refresh(self): ...

    def addstr(self, y, x, text, attr=0):
        assert 0 <= y < self.rows
        assert x >= 0 and x + width(text) <= self.cols
        assert "\n" not in text
        old = self.lines.get(y, "").ljust(x)
        self.lines[y] = old[:x] + text + old[x + len(text) :]

    @property
    def text(self):
        return "\n".join(self.lines.get(y, "") for y in range(self.rows))


class FakePlayer:
    def __init__(self):
        self.snapshot = Snapshot()
        self.calls = []

    def position(self):
        return 65.0, 200.0

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, *a))


class FakeClient:
    def __init__(self):
        self.fail = None

    def _reply(self, value):
        if self.fail:
            raise YouTubeMusicError(self.fail)
        return value

    def home(self):
        return self._reply(
            [Section("Quick picks", [SONGS[0], Playlist("PL1", "Mix", "9")]), Section("More", SONGS[1:3])]
        )

    def playlists(self):
        return self._reply([Playlist("PL1", "Road trip", "3")])

    def liked(self):
        return self._reply(SONGS[:2])

    def playlist_tracks(self, playlist_id):
        return self._reply(SONGS[3:6])

    def search(self, query):
        return self._reply(SONGS[6:8])

    def radio(self, seed):
        return self._reply(SONGS[8:])

    def reset(self): ...


class FakeAuth:
    logged_in = True

    def is_authenticated(self):
        return self.logged_in

    def logout(self):
        self.logged_in = False


@pytest.fixture
def ui(monkeypatch):
    monkeypatch.setattr(curses, "color_pair", lambda n: 0)
    app = TUI(FakeScreen(), FakePlayer(), None, FakeAuth(), FakeClient())
    yield app
    app.close()


@pytest.fixture
def jobs(ui):
    """Background work, which runs only when told to."""

    class Jobs(list):
        def finish(self, index):
            work, done = self[index]
            try:
                result, failure = work(), None
            except Exception as e:
                result, failure = None, e
            done(result, failure)

    held = Jobs()
    ui._background = lambda work, done: held.append((work, done))
    return held


def settle(app, check=lambda: True):
    """Wait for background work to be delivered."""
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        app._drain()
        if check() and not app.view.loading:
            return
        time.sleep(0.005)
    pytest.fail("background work did not finish")


def press(app, *keys):
    for key in keys:
        app.handle_key(key)


def playing(index=0, tracks=SONGS, **kw):
    return Snapshot(tuple(tracks), index, Status.PLAYING, **kw)


def test_home_loads_and_starts_on_the_first_track(ui):
    ui.switch_tab(Tab.HOME)
    assert "Loading" in (ui._draw() or ui.screen.text)
    settle(ui)
    assert ui.view.current == SONGS[0]
    ui._draw()
    assert "Quick picks" in ui.screen.text
    assert "Mix (9 tracks)" in ui.screen.text


def test_failures_are_shown_rather_than_looking_empty(ui):
    ui.client.fail = "no network"
    ui.switch_tab(Tab.HOME)
    settle(ui)
    ui._draw()
    assert "no network" in ui.screen.text


def test_cursor_skips_headers(ui):
    view = View(items=[Header("a"), 1, Header("b"), 2], selected=1)
    view.move(1)
    assert view.selected == 3
    view.move(-1)
    assert view.selected == 1
    view.move(-1)
    assert view.selected == 1


def test_enter_plays_a_track_and_its_radio_follows(ui):
    ui.switch_tab(Tab.HOME)
    settle(ui)
    press(ui, "\n")
    assert ui.player.calls == [("play", [SONGS[0]], 0)]
    ui.on_player(playing(tracks=SONGS[:1]))
    settle(ui, lambda: len(ui.player.calls) == 2)
    assert ui.player.calls[1] == ("append", SONGS[8:], 0)


def test_radio_is_tied_to_the_queue_it_was_for(ui, jobs):
    """The player drops it if that queue is gone; see test_player.py."""
    ui.on_player(playing(tracks=SONGS[:1], session=1))
    ui._play([SONGS[1]])
    jobs.finish(0)
    assert ui.player.calls[-1] == ("append", SONGS[8:], 1)
    ui.on_player(playing(tracks=SONGS[1:2], session=2))
    jobs.finish(1)
    assert ui.player.calls[-1] == ("append", SONGS[8:], 2)


def test_failed_radio_is_retried_after_a_while(ui, jobs, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: now)
    ui.client.fail = "no network"
    ui.on_player(playing(tracks=SONGS[:1]))
    jobs.finish(0)
    assert "no network" in ui.status
    now += 29
    ui._extend_radio()
    assert len(jobs) == 1
    now += 2
    ui._extend_radio()
    ui._extend_radio()
    assert len(jobs) == 2


def test_radio_is_not_refetched_for_the_same_track(ui, jobs):
    fetched = []
    ui.client.radio = lambda seed: fetched.append(seed) or []
    for _ in range(5):
        ui.on_player(playing(tracks=SONGS[:1]))
    assert len(jobs) == 1
    jobs.finish(0)
    assert fetched == ["t0"]


def test_playlist_opens_and_backs_out(ui):
    press(ui, "2")
    settle(ui)
    press(ui, "\n")
    settle(ui)
    assert ui.view.title == "Road trip"
    assert ui.view.items == SONGS[3:6]
    press(ui, curses.KEY_BACKSPACE)
    assert ui.view.current == Playlist("PL1", "Road trip", "3")


def test_backing_out_while_loading_discards_the_result(ui, jobs):
    press(ui, "2")
    jobs.finish(0)
    press(ui, "\n", "\x1b")
    status = ui.status
    jobs.finish(1)
    assert ui.view.items == [Playlist("PL1", "Road trip", "3")]
    assert ui.status == status


def test_shift_p_plays_a_whole_playlist(ui):
    press(ui, "2")
    settle(ui)
    press(ui, "P")
    settle(ui, lambda: ui.player.calls)
    assert ui.player.calls == [("play", SONGS[3:6], 0)]


def test_search(ui):
    press(ui, "/", *"dafq", curses.KEY_BACKSPACE, *"t é")
    ui._draw()
    assert "Search: daft é" in ui.screen.text
    press(ui, "\n")
    assert ui.tab is Tab.SEARCH
    settle(ui)
    assert ui.view.items == SONGS[6:8]
    ui._draw()
    assert "2 results" in ui.screen.text


def test_typing_a_search_does_not_trigger_shortcuts(ui):
    press(ui, "/", "q", "n", "x", "\x1b")
    assert ui.running
    assert ui.player.calls == []
    assert ui.prompt is None


def test_newer_search_wins(ui, jobs):
    ui.client.search = lambda q: [Track(id=q)]
    ui.search("slow")
    ui.search("fast")
    jobs.finish(1)
    assert ui.view.items == [Track(id="fast")]
    jobs.finish(0)
    assert ui.view.items == [Track(id="fast")]


def test_results_of_the_last_search_cannot_be_played_while_searching(ui, jobs):
    ui.search("one")
    jobs.finish(0)
    ui.search("two")
    press(ui, "\n")
    assert ui.player.calls == []
    ui.client.fail = "no network"
    jobs.finish(1)
    assert ui.view.items == []


def test_queue_tab(ui):
    ui.on_player(playing(index=2))
    press(ui, "u")
    assert ui.view.selected == 2
    press(ui, "j", "j", "\n")
    assert ui.player.calls[-1] == ("jump", 4, "t4")
    press(ui, "d")
    assert ui.player.calls[-1] == ("remove", 4, "t4")


def test_d_elsewhere_removes_the_upcoming_track(ui):
    ui.on_player(playing(index=2))
    press(ui, "d")
    assert ui.player.calls[-1] == ("remove", 3, "t3")
    ui.on_player(playing(index=len(SONGS) - 1))
    press(ui, "d")
    assert "No upcoming" in ui.status


@pytest.mark.parametrize(
    ("key", "call"),
    [
        (" ", ("toggle_pause",)),
        ("n", ("next",)),
        ("p", ("prev",)),
        (curses.KEY_RIGHT, ("seek", 5)),
        ("[", ("seek", -30)),
        ("9", ("adjust_volume", -5)),
        ("m", ("cycle_mode",)),
        ("x", ("stop",)),
    ],
)
def test_playback_keys(ui, key, call):
    press(ui, key)
    assert ui.player.calls == [call]


def test_every_tab_is_reachable(ui):
    for tab in Tab:
        press(ui, str(tab + 1))
        assert ui.tab is tab
    press(ui, "\t")
    assert ui.tab is Tab.HOME
    press(ui, curses.KEY_BTAB)
    assert ui.tab is Tab.ACCOUNT


def test_logout_discards_personal_data(ui):
    press(ui, "3")
    settle(ui)
    press(ui, "6")
    ui.view.selected = len(ui.view.items) - 1
    press(ui, "\n")
    assert not ui.auth.logged_in
    assert ui.views[Tab.LIKED][0].items == []


def test_save_reports_success_and_failure(ui, tmp_path):
    class Saver:
        def save(self, track, directory, cancel):
            if track.id == "t1":
                raise OSError("disk full")
            return tmp_path / "x.opus"

    ui.downloader = Saver()
    ui.view.items = SONGS[:2]
    press(ui, "s")
    settle(ui, lambda: ui.status.startswith("Saved"))
    ui.view.selected = 1
    press(ui, "s")
    settle(ui, lambda: ui.status == "Not saved: disk full")


def test_player_bar(ui):
    ui.on_player(playing(index=1, transition="bass_swap"))
    ui._draw()
    assert "▶ Song 1" in ui.screen.text
    assert "1:05/3:20" in ui.screen.text
    assert "Next: Song 2   [bass swap]" in ui.screen.text


@pytest.mark.parametrize("size", [(1, 1), (9, 39), (10, 40), (12, 41), (60, 250)])
@pytest.mark.parametrize("title", ["宇多田ヒカル" * 20, "👩‍👩‍👧 family\x00\x1b[2J\nnewline", "é" * 300, ""])
def test_drawing_survives_any_title_and_size(ui, size, title):
    ui.screen = FakeScreen(*size)
    track = Track(id="x", title=title, artist=title, duration_sec=10)
    ui.on_player(playing(tracks=[track] * 3))
    for tab in (Tab.QUEUE, Tab.ACCOUNT):
        ui.switch_tab(tab)
        ui._draw()
    ui.help = True
    ui._draw()


def test_needs_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(tui_module.sys.stdin, "isatty", lambda: False)
    assert tui_module.run() == 1
    assert "needs a terminal" in capsys.readouterr().err


def test_removal_is_reported_once_it_happens(ui):
    ui.on_player(playing(index=0))
    press(ui, "d", "d")
    assert ui.status == "Removing Song 1..."
    ui.on_player(playing(index=0, tracks=[SONGS[0], *SONGS[2:]]))
    assert ui.status == "Removed Song 1"


def test_mode_is_reported_once_it_changes(ui):
    ui.on_player(playing(mode=PlaybackMode.STREAM))
    assert ui.status == "Mode: Stream"


def test_all_help_can_be_read_on_a_small_terminal(ui):
    ui.screen = FakeScreen(24, 80)
    press(ui, "?")
    seen = ""
    for _ in range(10):
        ui._draw()
        seen += ui.screen.text
        press(ui, curses.KEY_DOWN)
    assert "quit" in seen.split("Enter play")[-2]
    assert all(line.strip() in seen for line in tui_module._HELP.splitlines())
    press(ui, "x")
    assert not ui.help
    assert ui.player.calls == []


def test_browser_that_cannot_be_opened(ui):
    ui.auth.open_browser_for_login = lambda: False
    ui._account("open")
    assert "Couldn't open a browser" in ui.status


def test_closing_abandons_saves_and_never_writes_to_the_closed_pipe(monkeypatch):
    app = TUI(FakeScreen(), FakePlayer(), None, FakeAuth(), FakeClient())
    stopped = []

    class Saver:
        def save(self, track, directory, cancel):
            assert cancel.wait(5)
            stopped.append(track)

    app.downloader = Saver()
    app.view.items = SONGS[:1]
    press(app, "s")
    written = []
    monkeypatch.setattr(tui_module.os, "write", lambda fd, data: written.append(fd))
    app.close()
    assert stopped == SONGS[:1]
    assert written == []
