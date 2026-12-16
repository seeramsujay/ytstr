"""Data types shared across ytstr."""

from dataclasses import dataclass, field
from enum import Enum


class PlaybackMode(Enum):
    """How tracks are fetched and joined."""

    NO_MIX = "no_mix"  # plain gapless playback
    LIGHT_MIX = "light_mix"  # equal-power crossfade
    STREAM = "stream"  # like NO_MIX, but never writes to disk
    AUTO_DJ = "auto_dj"  # transition chosen to suit each pair of tracks

    @property
    def label(self) -> str:
        return _MODE_LABELS[self]

    @property
    def mixes(self) -> bool:
        """Whether tracks are blended into one another."""
        return self in (PlaybackMode.AUTO_DJ, PlaybackMode.LIGHT_MIX)

    def following(self) -> "PlaybackMode":
        """The mode after this one, for cycling through them."""
        modes = list(PlaybackMode)
        return modes[(modes.index(self) + 1) % len(modes)]


_MODE_LABELS = {
    PlaybackMode.NO_MIX: "Direct",
    PlaybackMode.LIGHT_MIX: "Light Mix",
    PlaybackMode.STREAM: "Stream",
    PlaybackMode.AUTO_DJ: "Auto-DJ",
}


class TransitionType(Enum):
    """DJ transition styles."""

    FADE = "fade"
    BLEND = "blend"
    CUT_IN = "cut_in"
    RISE = "rise"
    BASS_SWAP = "bass_swap"
    FILTER_WASH = "filter_wash"
    MELT = "melt"
    TAPE_STOP = "tape_stop"


@dataclass(frozen=True, slots=True)
class Track:
    """A YouTube or YouTube Music track."""

    id: str
    title: str = "Unknown Title"
    artist: str | None = None
    duration_sec: float = 0.0  # 0 when unknown

    @property
    def web_url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"

    def display_title(self) -> str:
        # Plenty of YouTube titles already begin with the artist.
        if not self.artist or self.title.lower().startswith(self.artist.lower()):
            return self.title
        return f"{self.artist} - {self.title}"


@dataclass(frozen=True, slots=True)
class Playlist:
    """A playlist or album whose tracks have not been loaded yet."""

    id: str
    title: str
    count: str = ""


@dataclass(frozen=True, slots=True)
class Section:
    """A titled group of tracks and playlists, as on the home feed."""

    title: str
    items: list[Track | Playlist] = field(default_factory=list)
