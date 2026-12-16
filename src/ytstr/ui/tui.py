"""Interactive terminal interface.

Everything here runs on the main thread. Background threads only fetch data and
hand back a callable through `TUI.post`, which wakes the main loop; between
events the process sleeps.
"""

from __future__ import annotations

import contextlib
import curses
import locale
import logging
import os
import select
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from logging.handlers import RotatingFileHandler
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any

from ytstr.config import LOG_FILE, VERSION
from ytstr.core.types import PlaybackMode, Playlist, Section, Track
from ytstr.media.cache import AudioCache
from ytstr.media.ytdlp import Downloader
from ytstr.playback.player import Player, Snapshot, Status
from ytstr.ui import mediakeys
from ytstr.ui.text import clock, fit, progress, width
from ytstr.ytm.auth import AuthManager
from ytstr.ytm.client import YouTubeMusicClient

logger = logging.getLogger(__name__)

_RADIO_REFILL = 5  # fetch more once this few tracks are left
_RADIO_RETRY = 30.0  # seconds
_MUSIC_DIR = Path("~/Music").expanduser()

_HELP = """\
1-6, Tab, Shift+Tab   switch tab
Up/Down, k/j          move
PgUp/PgDn             move by 10
Enter                 play, or open a playlist
Backspace, Esc        back out of a playlist
P (shift)             play the selected playlist
r                     start a radio from the selected track
Space                 pause / resume
Left/Right, h/l       seek 5 seconds
[ / ]                 seek 30 seconds
n . >                 next track
p , <                 previous track
9 - / 0 +             volume down / up
d, Delete             remove from the queue
m                     change playback mode
x                     stop
s                     save the selected track to ~/Music
/                     search
u                     show the queue
q                     quit"""


class Tab(IntEnum):
    HOME = 0
    PLAYLISTS = 1
    LIKED = 2
    QUEUE = 3
    SEARCH = 4
    ACCOUNT = 5


_TAB_NAMES = {
    Tab.HOME: "Recommended",
    Tab.PLAYLISTS: "Playlists",
    Tab.LIKED: "Liked Songs",
    Tab.QUEUE: "Radio Queue",
    Tab.SEARCH: "Search",
    Tab.ACCOUNT: "Account",
}


@dataclass(frozen=True)
class Header:
    title: str


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    detail: str


@dataclass
class View:
    """A scrollable list."""

    title: str = ""
    items: list[Any] = field(default_factory=list)
    selected: int = 0
    scroll: int = 0
    empty: str = "Nothing here."
    loaded: bool = False
    loading: str = ""
    request: int = 0  # latest request; results of earlier ones are ignored

    @property
    def current(self) -> Any:
        return self.items[self.selected] if 0 <= self.selected < len(self.items) else None

    def show(self, items: list[Any]) -> None:
        """Replace the contents, starting from the top."""
        self.items, self.selected, self.scroll = items, 0, 0
        if len(items) > 1 and isinstance(items[0], Header):
            self.selected = 1

    def move(self, delta: int) -> None:
        target = max(0, min(len(self.items) - 1, self.selected + delta))
        if isinstance(self.current_at(target), Header):
            step = 1 if delta > 0 else -1
            target += step if 0 <= target + step < len(self.items) else -step
        self.selected = max(0, target)

    def current_at(self, index: int) -> Any:
        return self.items[index] if 0 <= index < len(self.items) else None

    def scroll_to_selection(self, height: int) -> None:
        self.scroll = min(self.scroll, self.selected, max(0, len(self.items) - 1))
        self.scroll = max(self.scroll, self.selected - height + 1)


class Color(IntEnum):
    ACCENT = 1
    GOOD = 3
    FRAME = 4
    WARN = 5


class TUI:
    def __init__(
        self,
        screen: Any,
        player: Player,
        downloader: Downloader,
        auth: AuthManager,
        client: YouTubeMusicClient,
    ):
        self.screen = screen
        self.player = player
        self.downloader = downloader
        self.auth = auth
        self.client = client

        self.tab = Tab.HOME
        self.views: dict[Tab, list[View]] = {tab: [View()] for tab in Tab}
        self.views[Tab.HOME][0].empty = "No recommendations. Press / to search, or 6 to log in."
        self.views[Tab.PLAYLISTS][0].empty = self.views[Tab.LIKED][0].empty = "Nothing here. Press 6 to log in."
        self.views[Tab.QUEUE][0].empty = "The queue is empty."
        self.views[Tab.SEARCH][0].empty = "Press / to search YouTube Music."

        self.snap: Snapshot = player.snapshot
        self.status = "Press ? for help."
        self.prompt: str | None = None  # text typed so far, while searching
        self.help = False
        self.help_scroll = 0
        self.running = True

        self._play_token = 0  # changes whenever something else is asked to play
        self._radio_seed: tuple[int, str] | None = None  # session and track we last asked to be followed
        self._radio_retry = 0.0  # when that may be tried again, having failed
        self._removing: Track | None = None
        self._saves: list[threading.Thread] = []
        self._closing = threading.Event()
        self._wake_lock = threading.Lock()
        self._posted: SimpleQueue[Callable[[], None]] = SimpleQueue()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_w, False)

    # -- Main loop -------------------------------------------------------

    def post(self, fn: Callable[..., None], *args: Any) -> None:
        """Run something on the main thread. Safe to call from any thread."""
        self._posted.put(lambda: fn(*args))
        with self._wake_lock, contextlib.suppress(OSError):  # full means a wake-up is already due
            if not self._closing.is_set():
                os.write(self._wake_w, b"x")

    def run(self) -> None:
        self._load_tab()
        while self.running:
            self._draw()
            playing = self.snap.status is Status.PLAYING and not self.snap.paused
            ready, _, _ = select.select([sys.stdin, self._wake_r], [], [], 0.5 if playing else 5.0)
            if self._wake_r in ready:
                os.read(self._wake_r, 4096)
            self._drain()
            self._extend_radio()
            self._read_keys()

    def close(self) -> None:
        """Abandon whatever is still going on in the background."""
        with self._wake_lock:
            self._closing.set()
            os.close(self._wake_r)
            os.close(self._wake_w)
        for thread in self._saves:
            thread.join(timeout=3.0)

    def _drain(self) -> None:
        with contextlib.suppress(Empty):
            while True:
                fn = self._posted.get_nowait()
                try:
                    fn()
                except Exception:
                    logger.exception("UI update failed")

    def _read_keys(self) -> None:
        while self.running:
            try:
                key = self.screen.get_wch()
            except curses.error:  # nothing more to read
                return
            self.handle_key(key)

    def _background(self, work: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> threading.Thread:
        def job() -> None:
            result, failure = None, None
            try:
                result = work()
            except Exception as e:
                logger.info("background task failed", exc_info=True)
                failure = e
            self.post(done, result, failure)

        thread = threading.Thread(target=job, daemon=True, name="ytstr-ui-job")
        thread.start()
        return thread

    def _load(self, view: View, message: str, work: Callable[[], list[Any]], summary: str = "") -> None:
        """Fill a view in the background."""
        view.request += 1
        request = view.request
        view.loading = message

        def done(items: list[Any] | None, failure: Exception | None) -> None:
            if view.request != request:
                return
            view.loading = ""
            if failure is not None:
                self.status = f"Error: {failure}"
                return
            view.loaded = True
            view.show(items or [])
            if summary:
                self.status = summary.format(n=len(view.items))

        self._background(work, done)

    # -- Tabs ------------------------------------------------------------

    @property
    def view(self) -> View:
        return self.views[self.tab][-1]

    def switch_tab(self, tab: Tab) -> None:
        self.tab = tab
        self._load_tab()

    def _load_tab(self) -> None:
        view = self.view
        if self.tab is Tab.QUEUE:
            self._refresh_queue()
            view.selected = max(0, self.snap.index)
            return
        if self.tab is Tab.ACCOUNT:
            view.show(self._account_items())
            return
        if view.loaded or view.loading:
            return
        if self.tab is Tab.HOME:
            self._load(view, "Loading recommendations...", lambda: _flatten(self.client.home()))
        elif self.tab is Tab.PLAYLISTS:
            self._load(view, "Loading your playlists...", self.client.playlists, "{n} playlists")
        elif self.tab is Tab.LIKED:
            self._load(view, "Loading liked songs...", self.client.liked, "{n} liked songs")

    def _refresh_queue(self) -> None:
        view = self.views[Tab.QUEUE][0]
        view.items = list(self.snap.tracks)
        view.selected = max(0, min(view.selected, len(view.items) - 1))

    def _account_items(self) -> list[Action]:
        logged_in = self.auth.is_authenticated()
        items = [
            Action("status", "Status", "Logged in" if logged_in else "Not logged in (public catalogue only)"),
            Action("auto", "Log in automatically", "use the session of any installed browser"),
            Action("zen", "Log in with Zen Browser", "use the session of Zen Browser"),
            Action("open", "Open YouTube Music", "sign in using your browser first"),
        ]
        if logged_in:
            items.append(Action("logout", "Log out", "forget the saved session"))
        return items

    # -- Player ----------------------------------------------------------

    def on_player(self, snap: Snapshot) -> None:
        before, self.snap = self.snap, snap
        if snap.tracks != before.tracks:
            self._refresh_queue()
            if self._removing and len(snap.tracks) < len(before.tracks):
                self.status = f"Removed {self._removing.display_title()}"
            self._removing = None
        if snap.mode is not before.mode:
            self.status = f"Mode: {snap.mode.label}"
        if snap.error and snap.error != before.error:
            self.status = f"Error: {snap.error}"
        elif snap.status is Status.ENDED and before.status is not Status.ENDED:
            self.status = "End of queue."
        self._extend_radio()

    def _play(self, tracks: list[Track], index: int = 0) -> None:
        self._play_token += 1
        self.status = f"Playing {tracks[index].display_title()}"
        self.player.play(tracks, index)

    def _extend_radio(self) -> None:
        """Keep the music going when the queue is running out."""
        snap = self.snap
        if snap.status not in (Status.LOADING, Status.PLAYING) or not snap.tracks:
            return
        seed = (snap.session, snap.tracks[-1].id)
        if len(snap.tracks) - snap.index > _RADIO_REFILL:
            return
        if seed == self._radio_seed and not 0 < self._radio_retry <= time.monotonic():
            return
        self._radio_seed, self._radio_retry = seed, 0.0

        def done(tracks: list[Track] | None, failure: Exception | None) -> None:
            if seed != self._radio_seed:
                return
            if failure is not None:
                self.status = f"Radio unavailable: {failure}"
                self._radio_retry = time.monotonic() + _RADIO_RETRY
            elif tracks:
                self.player.append(tracks, snap.session)

        self._background(lambda: self.client.radio(seed[1]), done)

    # -- Input -----------------------------------------------------------

    def handle_key(self, key: str | int) -> None:
        if key == curses.KEY_RESIZE:
            return
        if self.prompt is not None:
            self._prompt_key(key)
            return
        if self.help:
            if step := _SCROLL.get(key):
                self.help_scroll += step
            else:
                self.help = False
            return
        if action := _KEYS.get(key):
            action(self)

    def _prompt_key(self, key: str | int) -> None:
        assert self.prompt is not None
        if key in ("\n", "\r", curses.KEY_ENTER):
            query, self.prompt = self.prompt.strip(), None
            if query:
                self.search(query)
        elif key == "\x1b":
            self.prompt = None
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self.prompt = self.prompt[:-1]
        elif key == "\x15":  # Ctrl-U
            self.prompt = ""
        elif isinstance(key, str) and key.isprintable():
            self.prompt += key

    def search(self, query: str) -> None:
        self.tab = Tab.SEARCH
        del self.views[Tab.SEARCH][1:]
        self.view.empty = f"No results for '{query}'."
        self.view.show([])  # or Enter would play a result of the last search
        self._load(self.view, f"Searching for '{query}'...", lambda: self.client.search(query), "{n} results")

    def activate(self) -> None:
        item = self.view.current
        if isinstance(item, Action):
            self._account(item.id)
        elif isinstance(item, Playlist):
            self._open_playlist(item)
        elif isinstance(item, Track):
            if self.tab is Tab.QUEUE:
                self.player.jump(self.view.selected, item.id)
            else:
                self._play([item])

    def start_radio(self) -> None:
        if isinstance(self.view.current, Track):
            self._play([self.view.current])

    def _open_playlist(self, playlist: Playlist) -> None:
        view = View(title=playlist.title, empty="This playlist is empty.")
        self.views[self.tab].append(view)
        self._load(
            view, f"Opening {playlist.title}...", lambda: self.client.playlist_tracks(playlist.id), "{n} tracks"
        )  # fmt: skip

    def back(self) -> None:
        if len(self.views[self.tab]) > 1:
            self.views[self.tab].pop().request += 1  # ignore it if still loading

    def play_playlist(self) -> None:
        item = self.view.current
        if len(self.views[self.tab]) > 1:  # inside a playlist: play it from the selected track
            if isinstance(item, Track):
                self._play(list(self.view.items), self.view.selected)
            return
        if not isinstance(item, Playlist):
            return
        self.status = f"Loading {item.title}..."
        self._play_token += 1
        token = self._play_token

        def done(tracks: list[Track] | None, failure: Exception | None) -> None:
            if token != self._play_token:  # something else was started meanwhile
                return
            if failure is not None:
                self.status = f"Error: {failure}"
            elif tracks:
                self._play(tracks)
            else:
                self.status = f"{item.title} is empty."

        self._background(lambda: self.client.playlist_tracks(item.id), done)

    def remove(self) -> None:
        index = self.view.selected if self.tab is Tab.QUEUE else self.snap.index + 1
        if 0 <= index < len(self.snap.tracks):
            track = self.snap.tracks[index]
            self.player.remove(index, track.id)
            self._removing = track
            self.status = f"Removing {track.display_title()}..."
        else:
            self.status = "No upcoming track to remove."

    def save(self) -> None:
        track = self.view.current
        if not isinstance(track, Track):
            return
        self.status = f"Saving {track.display_title()}..."

        def done(path: Path | None, failure: Exception | None) -> None:
            self.status = f"Not saved: {failure}" if failure is not None else f"Saved {path}"

        self._saves = [t for t in self._saves if t.is_alive()]
        self._saves.append(self._background(lambda: self.downloader.save(track, _MUSIC_DIR, self._closing), done))

    def cycle_mode(self) -> None:
        self.player.cycle_mode()

    def stop(self) -> None:
        self._play_token += 1
        self.player.stop()
        self.status = "Stopped."

    def quit(self) -> None:
        self.running = False

    def _account(self, action: str) -> None:
        if action == "open":
            opened = self.auth.open_browser_for_login()
            self.status = (
                "Opened YouTube Music in your browser."
                if opened
                else "Couldn't open a browser. Go to https://music.youtube.com and sign in."
            )
        elif action == "logout":
            self.auth.logout()
            self._login_changed()
            self.status = "Logged out."
        elif action in ("auto", "zen"):
            self.status = "Looking for a browser session..."

            def done(result: tuple[bool, str] | None, failure: Exception | None) -> None:
                ok, message = result or (False, str(failure))
                self.status = message
                if ok:
                    self._login_changed()

            self._background(lambda: self.auth.import_cookies_from_browser(action), done)

    def _login_changed(self) -> None:
        self.client.reset()
        for tab in (Tab.HOME, Tab.PLAYLISTS, Tab.LIKED):
            for view in self.views[tab]:
                view.request += 1
            self.views[tab] = [View(empty=self.views[tab][0].empty)]
        self._load_tab()

    # -- Drawing ---------------------------------------------------------

    def _put(self, y: int, text: str, attr: int = 0, x: int = 0, pad: bool = True) -> None:
        # The last column is left alone: writing the bottom-right cell is an error in curses.
        with contextlib.suppress(curses.error):
            self.screen.addstr(y, x, fit(text, self._cols - 1 - x, pad), attr)

    def _draw(self) -> None:
        rows, self._cols = self.screen.getmaxyx()
        self.screen.erase()
        if rows < 10 or self._cols < 40:
            self._put(0, "Terminal too small")
        else:
            self._draw_header()
            if self.help:
                self._draw_help(3, rows - 8)
            else:
                self._draw_list(3, rows - 8)
            self._draw_player(rows)
        self.screen.refresh()

    def _draw_header(self) -> None:
        self._put(0, f" ytstr v{VERSION}", curses.color_pair(Color.ACCENT) | curses.A_BOLD)
        logged_in = self.auth.is_authenticated()
        right = f"[{'Logged in' if logged_in else 'Not logged in'}] [{self.snap.mode.label}]"
        x = self._cols - width(right) - 2
        if x > 20:
            self._put(0, right, curses.color_pair(Color.GOOD if logged_in else Color.WARN), x)

        if self.view.title:
            tabs = f" {_TAB_NAMES[self.tab]} > {self.view.title}   (Backspace: back)"
        else:
            tabs = " " + " ".join(
                f"[{i + 1} {name}]" if tab is self.tab else f" {i + 1} {name} "
                for i, (tab, name) in enumerate(_TAB_NAMES.items())
            )
        self._put(1, tabs, curses.color_pair(Color.FRAME) | curses.A_REVERSE)

    def _draw_help(self, top: int, height: int) -> None:
        lines = _HELP.splitlines()
        most = max(0, len(lines) - height)
        self.help_scroll = max(0, min(self.help_scroll, most))
        for i, line in enumerate(lines[self.help_scroll : self.help_scroll + height]):
            self._put(top + i, "  " + line)
        if most:
            self._put(top - 1, "  Up/Down for more, any other key to close", curses.color_pair(Color.WARN))

    def _draw_list(self, top: int, height: int) -> None:
        view = self.view
        if view.loading or not view.items:
            self._put(top + 1, "  " + (view.loading or view.empty), curses.color_pair(Color.WARN))
            return
        view.scroll_to_selection(height)
        for row, index in enumerate(range(view.scroll, min(view.scroll + height, len(view.items)))):
            text, attr = self._row(view.items[index], index)
            if index == view.selected:
                attr = curses.A_REVERSE | curses.A_BOLD
            self._put(top + row, text, attr)

    def _row(self, item: Any, index: int) -> tuple[str, int]:
        if isinstance(item, Header):
            return f" {item.title}", curses.color_pair(Color.FRAME) | curses.A_BOLD
        if isinstance(item, Playlist):
            count = f" ({item.count} tracks)" if item.count else ""
            return f"   + {item.title}{count}", curses.color_pair(Color.FRAME)
        if isinstance(item, Action):
            return f"   {item.title} - {item.detail}", 0
        current = self.snap.current
        playing = current is not None and item.id == current.id
        if self.tab is Tab.QUEUE:
            playing = playing and index == self.snap.index
        length = f"  {clock(item.duration_sec)}" if item.duration_sec else ""
        text = f" {'▶' if playing else ' '} {item.display_title()}{length}"
        return text, curses.color_pair(Color.GOOD) if playing else 0

    def _draw_player(self, rows: int) -> None:
        self._put(rows - 5, "─" * (self._cols - 1), curses.color_pair(Color.FRAME))
        snap = self.snap
        if snap.current and snap.status is not Status.ENDED:
            elapsed, total = self.player.position()
            icon = "⏸" if snap.paused else "…" if snap.status is Status.LOADING else "▶"
            times = f" [{progress(elapsed, total, 20)}] {clock(elapsed)}/{clock(total) if total else '-:--'}"
            title = fit(f" {icon} {snap.current.display_title()}", self._cols - width(times) - 2, pad=False)
            self._put(rows - 4, title + times, curses.color_pair(Color.GOOD) | curses.A_BOLD)
            upcoming = snap.upcoming.display_title() if snap.upcoming else "-"
            mixed = f"   [{snap.transition.replace('_', ' ')}]" if snap.transition else ""
            self._put(rows - 3, f"   Next: {upcoming}{mixed}")

        if self.prompt is not None:
            self._put(rows - 2, f" Search: {self.prompt}█", curses.color_pair(Color.WARN) | curses.A_BOLD)
        else:
            self._put(rows - 2, f" {self.status}", curses.color_pair(Color.WARN))
        keys = " Enter play  Space pause  ←/→ seek  n/p skip  d remove  r radio  m mode  / search  ? help  q quit"
        self._put(rows - 1, keys, curses.color_pair(Color.FRAME) | curses.A_REVERSE)


def _flatten(sections: list[Section]) -> list[Any]:
    return [x for s in sections for x in (Header(s.title), *s.items)]


def _left(tui: TUI) -> None:
    # 'h' doubles as "back" inside a playlist.
    tui.back() if len(tui.views[tui.tab]) > 1 else tui.player.seek(-5)


def _open_prompt(tui: TUI) -> None:
    tui.prompt = ""


def _open_help(tui: TUI) -> None:
    tui.help, tui.help_scroll = True, 0


_SCROLL: dict[str | int, int] = {
    **dict.fromkeys((curses.KEY_UP, "k", "K"), -1),
    **dict.fromkeys((curses.KEY_DOWN, "j", "J"), 1),
    curses.KEY_PPAGE: -10,
    curses.KEY_NPAGE: 10,
}
_BINDINGS: list[tuple[tuple[str | int, ...], Callable[[TUI], Any]]] = [
    (("q", "Q"), TUI.quit),
    (("?",), _open_help),
    (("/",), _open_prompt),
    (("\t",), lambda t: t.switch_tab(Tab((t.tab + 1) % len(Tab)))),
    ((curses.KEY_BTAB,), lambda t: t.switch_tab(Tab((t.tab - 1) % len(Tab)))),
    (("u", "U"), lambda t: t.switch_tab(Tab.QUEUE)),
    ((curses.KEY_UP, "k", "K"), lambda t: t.view.move(-1)),
    ((curses.KEY_DOWN, "j", "J"), lambda t: t.view.move(1)),
    ((curses.KEY_PPAGE,), lambda t: t.view.move(-10)),
    ((curses.KEY_NPAGE,), lambda t: t.view.move(10)),
    (("\n", "\r", curses.KEY_ENTER), TUI.activate),
    (("\x1b", "\x7f", "\b", curses.KEY_BACKSPACE), TUI.back),
    (("P",), TUI.play_playlist),
    (("r", "R"), TUI.start_radio),
    (("d", "D", curses.KEY_DC), TUI.remove),
    (("s", "S"), TUI.save),
    (("m", "M"), TUI.cycle_mode),
    (("x", "X"), TUI.stop),
    ((" ",), lambda t: t.player.toggle_pause()),
    (("n", "N", ".", ">"), lambda t: t.player.next()),
    (("p", ",", "<"), lambda t: t.player.prev()),
    ((curses.KEY_RIGHT, "l", "L"), lambda t: t.player.seek(5)),
    ((curses.KEY_LEFT,), lambda t: t.player.seek(-5)),
    (("h", "H"), _left),
    (("]", curses.KEY_SRIGHT), lambda t: t.player.seek(30)),
    (("[", curses.KEY_SLEFT), lambda t: t.player.seek(-30)),
    (("0", "+", "="), lambda t: t.player.adjust_volume(5)),
    (("9", "-", "_"), lambda t: t.player.adjust_volume(-5)),
]
_KEYS: dict[str | int, Callable[[TUI], Any]] = {key: action for keys, action in _BINDINGS for key in keys}
_KEYS |= {str(tab + 1): (lambda t, tab=tab: t.switch_tab(tab)) for tab in Tab}


def _setup_screen(screen: Any) -> None:
    screen.keypad(True)
    screen.nodelay(True)
    with contextlib.suppress(curses.error):
        curses.curs_set(0)
    with contextlib.suppress(curses.error):
        curses.use_default_colors()
        curses.init_pair(Color.ACCENT, curses.COLOR_RED, -1)
        curses.init_pair(Color.GOOD, curses.COLOR_GREEN, -1)
        curses.init_pair(Color.FRAME, curses.COLOR_CYAN, -1)
        curses.init_pair(Color.WARN, curses.COLOR_YELLOW, -1)


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def run(mode: PlaybackMode = PlaybackMode.NO_MIX) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("ytstr: the interactive interface needs a terminal", file=sys.stderr)
        return 1
    locale.setlocale(locale.LC_ALL, "")
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.WARNING,  # stderr would draw over the interface
        format="%(asctime)s %(threadName)s %(levelname)s %(message)s",
        handlers=[RotatingFileHandler(LOG_FILE, maxBytes=256 * 1024, backupCount=1, delay=True)],
    )
    signal.signal(signal.SIGTERM, _interrupt)
    signal.signal(signal.SIGHUP, _interrupt)

    cache = AudioCache()
    downloader = Downloader(cache)
    auth = AuthManager()
    ui: list[TUI] = []  # the player exists before the interface does
    player = None
    stop_keys = None
    try:
        player = Player(downloader, cache, mode, on_change=lambda s: ui[0].post(ui[0].on_player, s) if ui else None)
        stop_keys = mediakeys.listen(player)
        started = player

        def session(screen: Any) -> None:
            _setup_screen(screen)
            ui.append(TUI(screen, started, downloader, auth, YouTubeMusicClient(auth)))
            ui[0].run()

        os.environ.setdefault("ESCDELAY", "25")
        curses.wrapper(session)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if stop_keys:
            stop_keys()
        if player:
            player.close()
        if ui:
            ui[0].close()
        cache.close()


def main() -> int:
    """Entry point for ``ytstr-tui``."""
    from ytstr.cli import main as cli_main

    return cli_main(["--tui", *sys.argv[1:]])
