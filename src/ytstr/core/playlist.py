"""Saved playlists, kept one per line as ``name|url``."""

import os
import tempfile

from ytstr.config import PLAYLIST_FILE


def parse_playlists() -> list[dict[str, str]]:
    """Read the saved playlists."""
    try:
        text = PLAYLIST_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    playlists = []
    for line in text.splitlines():
        name, sep, url = line.partition("|")
        if sep and name.strip() and url.strip():
            playlists.append({"name": name.strip(), "url": url.strip()})
    return playlists


def save_playlists(playlists: list[dict[str, str]]) -> None:
    """Replace the saved playlists. The file is never left half-written."""
    PLAYLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=PLAYLIST_FILE.parent, prefix=".playlists-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(f"{p['name']}|{p['url']}\n" for p in playlists)
        os.replace(tmp, PLAYLIST_FILE)
    except BaseException:
        os.unlink(tmp)
        raise


def add_playlist(name: str, url: str) -> None:
    """Save a playlist. ``|`` separates fields in the file, so names can't contain it."""
    name = " ".join(name.replace("|", "/").split())
    save_playlists([*parse_playlists(), {"name": name, "url": url.strip()}])


def remove_playlist(index: int) -> dict[str, str] | None:
    """Remove and return the playlist at a 0-based index."""
    playlists = parse_playlists()
    if not 0 <= index < len(playlists):
        return None
    removed = playlists.pop(index)
    save_playlists(playlists)
    return removed
