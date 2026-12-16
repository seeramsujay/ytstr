"""YouTube Music browsing and search."""

from __future__ import annotations

import threading
from typing import Any

from ytstr.core.types import Playlist, Section, Track
from ytstr.ytm.auth import AuthManager

# Home sections that are personal even though their title mentions "hits".
_PERSONAL = ("listen again", "quick picks", "for you", "library", "favorites", "discover", "similar to", "fans of")


class YouTubeMusicError(RuntimeError):
    """A YouTube Music request failed."""


class YouTubeMusicClient:
    """Wraps ytmusicapi. Every method makes a network request."""

    def __init__(self, auth: AuthManager | None = None):
        self.auth = auth or AuthManager()
        self._ytm: Any = None
        self._rejected = False  # whether the saved login turned out to be unusable
        self._logins = 0
        self._lock = threading.Lock()

    def reset(self) -> None:
        """Pick up a change of login."""
        with self._lock:
            self._ytm, self._rejected = None, False
            self._logins += 1

    def _connect(self) -> tuple[Any, bool]:
        with self._lock:
            if self._ytm is not None:
                return self._ytm, self._rejected
            logins = self._logins

        from ytmusicapi import YTMusic

        rejected = False
        try:
            ytm = YTMusic(self.auth.get_auth_filepath())
        except Exception:  # unusable credentials: the public catalogue still works
            ytm, rejected = YTMusic(), True
        with self._lock:
            if logins == self._logins:  # otherwise this may be for an account since logged out
                self._ytm, self._rejected = ytm, rejected
        return ytm, rejected

    def _call(self, method: str, *args: Any, personal: bool = False, **kwargs: Any) -> Any:
        try:
            ytm, rejected = self._connect()
            if personal and rejected:
                raise YouTubeMusicError("your saved login no longer works. Log in again from the Account tab.")
            return getattr(ytm, method)(*args, **kwargs)
        except YouTubeMusicError:
            raise
        except Exception as e:
            raise YouTubeMusicError(str(e) or type(e).__name__) from e

    def home(self, limit: int = 6) -> list[Section]:
        """The home feed, without generic hit charts if logged in."""
        logged_in = self.auth.is_authenticated()
        sections = []
        for raw in _dicts(self._call("get_home", limit=limit)):
            title = str(raw.get("title") or "Featured")
            lower = title.lower()
            if logged_in and "hits" in lower and not any(k in lower for k in _PERSONAL):
                continue
            items = [x for x in map(_parse_item, _dicts(raw.get("contents"))) if x]
            if items:
                sections.append(Section(title, items))
        return sections

    def playlists(self, limit: int = 50) -> list[Playlist]:
        """The user's library playlists."""
        if not self.auth.is_authenticated():
            return []
        found = map(_parse_playlist, _dicts(self._call("get_library_playlists", personal=True, limit=limit)))
        return [p for p in found if p]

    def liked(self, limit: int = 100) -> list[Track]:
        """The user's liked songs."""
        if not self.auth.is_authenticated():
            return []
        return _tracks(self._call("get_liked_songs", personal=True, limit=limit))

    def playlist_tracks(self, playlist_id: str, limit: int = 100) -> list[Track]:
        """The tracks of a playlist or album."""
        if playlist_id.startswith("MPRE"):
            return _tracks(self._call("get_album", playlist_id))
        return _tracks(self._call("get_playlist", playlist_id, limit=limit))

    def search(self, query: str, limit: int = 30) -> list[Track]:
        """Songs matching a query."""
        results = self._call("search", query, filter="songs", limit=limit)
        return [t for t in map(parse_track, _dicts(results)) if t]

    def radio(self, track_id: str, limit: int = 25) -> list[Track]:
        """Tracks to follow the given one."""
        return _tracks(self._call("get_watch_playlist", videoId=track_id, limit=limit))


def _dicts(value: Any) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _tracks(response: Any) -> list[Track]:
    raw = response.get("tracks") if isinstance(response, dict) else None
    return [t for t in map(parse_track, _dicts(raw)) if t]


def _parse_item(item: dict) -> Track | Playlist | None:
    return parse_track(item) or _parse_playlist(item)


def _parse_playlist(item: dict) -> Playlist | None:
    playlist_id = item.get("playlistId")
    if not playlist_id and str(item.get("browseId") or "").startswith("MPRE"):
        playlist_id = item["browseId"]  # an album; artists also have a browseId but hold no tracks
    if not playlist_id:
        return None
    return Playlist(
        id=str(playlist_id),
        title=str(item.get("title") or "Untitled"),
        count=str(item.get("count") or item.get("itemCount") or ""),
    )


def _seconds(item: dict) -> float:
    if seconds := item.get("duration_seconds"):
        try:
            return max(0.0, float(seconds))
        except (TypeError, ValueError):
            return 0.0
    total = 0
    try:
        for part in str(item.get("duration") or item.get("length") or "0").split(":"):
            total = total * 60 + int(part)
    except ValueError:
        return 0.0
    return float(max(0, total))


def parse_track(item: dict) -> Track | None:
    """Convert a ytmusicapi result, or None if it isn't a playable track."""
    video_id = item.get("videoId")
    if not video_id:
        return None
    title = item.get("title")
    if isinstance(title, dict):
        title = title.get("text")
    artists = item.get("artists")
    names = [
        str(a["name"]) if isinstance(a, dict) else str(a)
        for a in (artists if isinstance(artists, list) else [])
        if not isinstance(a, dict) or a.get("name")
    ]
    return Track(
        id=str(video_id),
        title=str(title or "Unknown Title"),
        artist=", ".join(names) or None,
        duration_sec=_seconds(item),
    )
