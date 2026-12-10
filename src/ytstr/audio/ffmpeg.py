"""Thin wrappers around the ffmpeg and ffprobe executables."""

from __future__ import annotations

import os
import subprocess
import sys
from array import array
from collections.abc import Sequence

SAMPLE_RATE = 48000

PathArg = str | os.PathLike[str]


class FFmpegError(RuntimeError):
    """ffmpeg or ffprobe is missing, failed, or timed out."""


def run(cmd: Sequence[str], timeout: float = 30.0) -> bytes:
    """Run a command and return its stdout, raising FFmpegError on any failure."""
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            start_new_session=True,  # keep Ctrl-C in our terminal from killing it mid-write
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise FFmpegError(f"{cmd[0]}: {e}") from e
    if res.returncode != 0:
        detail = res.stderr.decode("utf-8", "replace").strip().splitlines()
        raise FFmpegError(f"{cmd[0]}: {detail[-1] if detail else f'exit status {res.returncode}'}")
    return res.stdout


def ffmpeg(*args: object, timeout: float = 30.0) -> bytes:
    return run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], timeout)


def probe_duration(path: PathArg) -> float:
    """Duration of a media file in seconds."""
    out = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        timeout=15.0,
    )
    try:
        return float(out)
    except ValueError as e:
        raise FFmpegError(f"no duration reported for {path}") from e


def probe_tag(path: PathArg, name: str) -> str:
    """A metadata tag of a media file, or an empty string."""
    entries = f"format_tags={name}:stream_tags={name}"  # some formats keep tags on the stream
    out = run(["ffprobe", "-v", "error", "-show_entries", entries, "-of", "default=nw=1:nk=1", str(path)], timeout=15.0)
    return out.decode("utf-8", "replace").strip()


def slice_args(path: PathArg, start: float, length: float) -> list[str]:
    """Input arguments selecting ``length`` seconds of ``path`` from ``start``."""
    return ["-ss", f"{max(0.0, start):.6f}", "-t", f"{length:.6f}", "-i", str(path)]


def samples(raw: bytes) -> array:
    """Interpret little-endian 16-bit PCM."""
    pcm = array("h")
    pcm.frombytes(raw[: len(raw) & ~1])
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm
