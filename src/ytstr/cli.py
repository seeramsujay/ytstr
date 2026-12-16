"""Command-line interface."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ytstr.config import GREEN, NC, VERSION
from ytstr.core.playlist import add_playlist, parse_playlists, remove_playlist
from ytstr.core.types import PlaybackMode
from ytstr.ui.terminal import error, info, success, warn

# Heavier modules are imported where they are used, so that each command only
# loads what it needs.


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ytstr",
        description=f"ytstr v{VERSION} - YouTube & YouTube Music audio player with Auto-DJ and an interactive TUI",
    )
    p.add_argument("target", nargs="?", help="YouTube URL, search query, or saved playlist number")
    p.add_argument("-v", "--version", action="version", version=f"ytstr v{VERSION}")
    p.add_argument("--tui", "--gui", action="store_true", help="open the interactive interface (the default)")
    p.add_argument(
        "--login",
        nargs="?",
        const="auto",
        metavar="BROWSER",
        help="log in to YouTube Music using a browser's session (zen, firefox, chrome, brave, edge, ...)",
    )
    p.add_argument("--logout", action="store_true", help="forget the YouTube Music login")

    saved = p.add_argument_group("saved playlists")
    saved.add_argument("--list", action="store_true", help="list saved playlists")
    saved.add_argument("--add", nargs=2, metavar=("NAME", "URL"), help="save a playlist")
    saved.add_argument("--remove", type=int, metavar="NUM", help="remove a saved playlist")

    play = p.add_argument_group("playback")
    play.add_argument("--no-mix", action="store_true", help="plain playback, without blending tracks")
    play.add_argument("--light-mix", action="store_true", help="simple crossfade between tracks")
    play.add_argument("--stream", action="store_true", help="plain playback that never writes to disk")
    play.add_argument("--no-shuffle", action="store_true", help="play in the original order")
    play.add_argument(
        "--save", nargs="?", const="~/Music/ytstr", metavar="DIR", help="also save tracks to DIR (default: %(const)s)"
    )
    play.add_argument("--ipc-socket", metavar="PATH", help="expose mpv's control socket at PATH")
    return p


def _mode(args: argparse.Namespace, default: PlaybackMode) -> PlaybackMode:
    if args.stream:
        return PlaybackMode.STREAM
    if args.no_mix:
        return PlaybackMode.NO_MIX
    if args.light_mix:
        return PlaybackMode.LIGHT_MIX
    return default


def _login(browser: str) -> int:
    from ytstr.ytm.auth import AuthManager

    auth = AuthManager()
    info(f"Connecting to YouTube Music via browser ({browser})...")
    auth.open_browser_for_login()
    ok, msg = auth.import_cookies_from_browser(browser)
    if ok:
        success(f"✓ {msg}")
        return 0
    warn(msg)
    return 1


def _remove(number: int) -> int:
    removed = remove_playlist(number - 1)
    if removed is None:
        error(f"Invalid playlist number: {number}")
        return 1
    success(f"Removed playlist: '{removed['name']}'")
    return 0


def _list() -> int:
    playlists = parse_playlists()
    if not playlists:
        info("No saved playlists. Add one with: ytstr --add NAME URL")
    for i, p in enumerate(playlists, 1):
        print(f"  {GREEN}{i}.{NC} {p['name']} ({p['url']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    if args.logout:
        from ytstr.ytm.auth import AuthManager

        AuthManager().logout()
        success("Logged out of YouTube Music.")
        return 0
    if args.login:
        return _login(args.login)
    try:
        if args.list:
            return _list()
        if args.add:
            add_playlist(*args.add)
            success(f"Added playlist: '{args.add[0]}'")
            return 0
        if args.remove is not None:
            return _remove(args.remove)
    except OSError as e:
        error(f"Saved playlists: {e}")
        return 1

    from ytstr.playback.mpv import MpvError

    try:
        if args.tui or not args.target:
            from ytstr.ui.tui import run as run_tui

            return run_tui(_mode(args, PlaybackMode.NO_MIX))

        target = args.target
        if target.isdigit():
            playlists = parse_playlists()
            if not 1 <= int(target) <= len(playlists):
                error(f"Saved playlist #{target} does not exist.")
                return 1
            chosen = playlists[int(target) - 1]
            target = chosen["url"]
            info(f"Playing saved playlist: {chosen['name']}")

        from ytstr.ui.console import play

        return play(
            target,
            _mode(args, PlaybackMode.AUTO_DJ),
            shuffle=not args.no_shuffle,
            save_dir=Path(args.save).expanduser() if args.save else None,
            ipc_socket=args.ipc_socket,
        )
    except MpvError as e:
        error(str(e))
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
