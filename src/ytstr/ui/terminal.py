"""Formatted terminal output."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ytstr.config import BOLD, CYAN, DIM, GREEN, MAGENTA, NC, RED, VERSION, YELLOW
from ytstr.core.types import PlaybackMode

if TYPE_CHECKING:
    from ytstr.playback.player import Snapshot


def info(msg: str) -> None:
    print(f"{CYAN}{msg}{NC}", flush=True)


def success(msg: str) -> None:
    print(f"{GREEN}{msg}{NC}", flush=True)


def warn(msg: str) -> None:
    print(f"{YELLOW}{msg}{NC}", flush=True)


def error(msg: str) -> None:
    print(f"{RED}Error: {msg}{NC}", file=sys.stderr, flush=True)


def print_banner(mode: PlaybackMode, save_dir: Path | None) -> None:
    print(f"\n{BOLD}ytstr v{VERSION}{NC}")
    print(f"{CYAN}Mode:{NC} {mode.label}")
    if save_dir:
        print(f"{MAGENTA}Saving to:{NC} {save_dir}")
    print(f"{YELLOW}Space=pause  ←/→=seek  9/0=volume  >/n=next  </p=prev  q=quit{NC}", flush=True)


def print_track_card(snap: Snapshot) -> None:
    track, upcoming = snap.current, snap.upcoming
    assert track
    print(f"\n{GREEN}[{snap.index + 1}/{len(snap.tracks)}]{NC} {YELLOW}{track.display_title()}{NC}")
    if snap.transition:
        print(f"{DIM}  ⚡ {snap.transition.replace('_', ' ')}{NC}")
    if upcoming:
        print(f"{DIM}  ↳ next: {upcoming.display_title()}{NC}")
    sys.stdout.flush()
