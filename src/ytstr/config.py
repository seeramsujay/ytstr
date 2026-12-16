"""Paths, limits and terminal styling."""

import os
import platform
from pathlib import Path

from ytstr import __version__

VERSION = __version__

# mpv, ffmpeg and node are often installed where a desktop launcher won't look.
_path = os.environ.get("PATH", os.defpath).split(os.pathsep)
for _dir in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")):
    if _dir not in _path and os.path.isdir(_dir):
        _path.append(_dir)
os.environ["PATH"] = os.pathsep.join(_path)

CONFIG_DIR = Path("~/.config/ytstr").expanduser()
PLAYLIST_FILE = CONFIG_DIR / "playlists"
YTM_AUTH_FILE = CONFIG_DIR / "ytm_auth.json"
CACHE_DIR = Path("~/.cache/ytstr").expanduser()
LOG_FILE = CACHE_DIR / "ytstr.log"

DEFAULT_CROSSFADE_SEC = 3.0


def _cache_limit() -> int:
    try:
        return max(0, int(os.environ["YTSTR_CACHE_MB"])) * 1024 * 1024
    except (KeyError, ValueError):
        return 200 * 1024 * 1024


CACHE_LIMIT_BYTES = _cache_limit()  # override with YTSTR_CACHE_MB

RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
MAGENTA = "\033[0;35m"
CYAN = "\033[0;36m"
BOLD = "\033[1m"
DIM = "\033[2m"
NC = "\033[0m"


def global_media_keys_enabled() -> bool:
    """Whether to listen for hardware media keys. YTSTR_MEDIA_KEYS=0/1 overrides.

    Off by default outside Linux: on macOS, pynput's listener aborts the process.
    """
    override = os.environ.get("YTSTR_MEDIA_KEYS", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    return platform.system() == "Linux"
