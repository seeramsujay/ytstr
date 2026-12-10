"""Fitting text into terminal columns."""

import unicodedata


def _width(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Cf", "Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def clean(s: str) -> str:
    """Drop control characters, which would move the cursor or worse."""
    return "".join(ch if unicodedata.category(ch) != "Cc" else " " for ch in s)


def width(s: str) -> int:
    """Number of terminal columns a string occupies."""
    return sum(map(_width, s))


def fit(s: str, columns: int, pad: bool = True) -> str:
    """Truncate with an ellipsis, and optionally pad, to exactly ``columns`` columns."""
    if columns <= 0:
        return ""
    s = clean(s)
    total = width(s)
    if total > columns:
        out, total = [], 1  # leave room for the ellipsis
        for ch in s:
            w = _width(ch)
            if total + w > columns:
                break
            out.append(ch)
            total += w
        s = "".join(out) + "…"
    return s + " " * (columns - total) if pad else s


def clock(seconds: float) -> str:
    """Format a duration as M:SS or H:MM:SS."""
    minutes, secs = divmod(int(max(0.0, seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def progress(elapsed: float, total: float, columns: int) -> str:
    """A text progress bar."""
    if total <= 0 or columns <= 0:
        return "-" * max(columns, 0)
    filled = int(min(1.0, max(0.0, elapsed / total)) * columns)
    return ("=" * (filled - 1) + ">" if filled else "") + "-" * (columns - filled)
