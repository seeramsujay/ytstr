"""Render the overlap between two tracks to a short WAV file.

Only the overlap is ever decoded. Everything outside it is played by mpv from
the original files, so each transition must start exactly where the outgoing
file stops and end exactly where the incoming file takes over, at unity gain
and normal speed, or the splice is audible.
"""

from __future__ import annotations

import sys
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path

from ytstr.audio.ffmpeg import SAMPLE_RATE, FFmpegError, PathArg, ffmpeg, samples, slice_args
from ytstr.core.types import TransitionType

_PREP = f"aresample={SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,asetnsamples=n=480:p=0"

# Average speed of a tape ramp between 100% and 10%.
_TAPE_END_SPEED = 0.1
_TAPE_CONSUMED = (1.0 + _TAPE_END_SPEED) / 2.0


@dataclass(frozen=True)
class Mix:
    """A rendered transition."""

    kind: TransitionType
    path: Path
    length: float  # seconds of audio in ``path``
    out_start: float  # where the outgoing file stops
    in_start: float  # where the incoming file takes over


def mix_length(kind: TransitionType, fade: float, out_avail: float, in_avail: float) -> float:
    """Length of a transition, never more than half of either track."""
    wanted = {
        TransitionType.BLEND: min(10.0, max(fade * 3, 6.0)),
        TransitionType.CUT_IN: 0.03,
        TransitionType.FILTER_WASH: fade + 2.0,
        TransitionType.MELT: fade + 4.0,
        TransitionType.TAPE_STOP: min(1.5, max(fade, 0.8)),
    }.get(kind, fade)
    return max(0.0, min(wanted, out_avail / 2, in_avail / 2))


def _sweep(name: str, start_hz: float, end_hz: float, length: float, steps: int = 40) -> str:
    """An exponential cutoff sweep for the filter instance called ``name``."""
    points = ";".join(
        f"{length * i / steps:.4f} {name} frequency {start_hz * (end_hz / start_hz) ** (i / steps):.1f}"
        for i in range(1, steps)
    )
    return f"asendcmd=c='{points}'"


def _outgoing(kind: TransitionType, n: float) -> str:
    fade = f"afade=t=out:st=0:d={n}:curve=qsin"
    if kind is TransitionType.BASS_SWAP:
        return f"[0:a:0]{_PREP},{_sweep('highpass@s', 80, 800, n)},highpass@s=f=80,{fade}[a]"
    if kind is TransitionType.FILTER_WASH:
        half = n / 2
        return (
            f"[0:a:0]{_PREP},asplit[w][r];[w]{_sweep('highpass@s', 80, 2000, n)},highpass@s=f=80[w1];"
            f"[r]bandpass=f=1400:width_type=h:w=1000,volume=4dB,afade=t=in:st={half}:d={half}:curve=qsin[r1];"
            f"[w1][r1]amix=inputs=2:normalize=0,{fade}[a]"
        )
    if kind is TransitionType.MELT:
        # Ease from the dry signal into the wet one so the filter doesn't drop in like a curtain.
        ease = min(1.0, n / 4)
        return (
            f"[0:a:0]{_PREP},asplit[d][w];[d]afade=t=out:st=0:d={ease}:curve=tri[d1];"
            f"[w]aecho=1:1:200|400|700:0.7|0.5|0.32,lowpass=f=3000,afade=t=in:st=0:d={ease}:curve=tri[w1];"
            f"[d1][w1]amix=inputs=2:duration=longest:normalize=0,{fade}[a]"
        )
    return f"[0:a:0]{_PREP},{fade}[a]"


def _incoming(kind: TransitionType, n: float) -> str:
    fade = f"afade=t=in:st=0:d={n}:curve=qsin"
    if kind is TransitionType.RISE:
        # Swell to +4 dB and settle back to unity, so the handover has no level step.
        return f"[1:a:0]{_PREP},{fade},volume=eval=frame:volume='pow(10,0.2*sin(PI*min(t/{n},1)))'[b]"
    if kind is TransitionType.BASS_SWAP:
        # Bring the bass back just before the handover rather than at it.
        back = min(0.4, n / 4)
        at = n - back
        return (
            f"[1:a:0]{_PREP},asplit[k][d];[k]highpass=f=120,afade=t=out:st={at}:d={back}:curve=tri[k1];"
            f"[d]afade=t=in:st={at}:d={back}:curve=tri[d1];[k1][d1]amix=inputs=2:normalize=0,{fade}[b]"
        )
    return f"[1:a:0]{_PREP},{fade}[b]"


def _render_graph(kind: TransitionType, n: float, out: list[str], inc: list[str], dest: Path) -> None:
    graph = (
        f"{_outgoing(kind, n)};{_incoming(kind, n)};"
        f"[a][b]amix=inputs=2:duration=longest:normalize=0,asetpts=N/SR/TB,"
        f"apad=whole_len={round(n * SAMPLE_RATE)},atrim=end_sample={round(n * SAMPLE_RATE)}[m]"
    )
    ffmpeg(*out, *inc, "-filter_complex", graph, "-map", "[m]", "-c:a", "pcm_s16le", "-f", "wav", dest)


def _warp(pcm: array, frames: int, stopping: bool) -> tuple[list[float], list[float]]:
    """Resample a stereo slice along a linear speed ramp, with level following speed."""
    left, right = pcm[0::2], pcm[1::2]
    left.append(0)
    right.append(0)
    last = len(left) - 2
    slope = (1.0 - _TAPE_END_SPEED) / (2 * frames)
    edge = min(int(0.2 * SAMPLE_RATE), frames)
    out_l, out_r = [0.0] * frames, [0.0] * frames
    for i in range(frames):
        x = i / frames
        if stopping:
            pos, db, rim = i - slope * i * i, -15.0 * x, (frames - i) / edge
        else:
            pos, db, rim = _TAPE_END_SPEED * i + slope * i * i, -15.0 * (1.0 - x), i / edge
        j = int(pos)
        if j > last:
            continue
        frac = pos - j
        gain = 10 ** (db / 20) * min(1.0, rim)
        out_l[i] = gain * (left[j] + (left[j + 1] - left[j]) * frac)
        out_r[i] = gain * (right[j] + (right[j + 1] - right[j]) * frac)
    return out_l, out_r


def _render_tape_stop(n: float, out: list[str], inc: list[str], dest: Path) -> None:
    frames = round(n * SAMPLE_RATE)
    pcm_args = ("-f", "s16le", "-ar", SAMPLE_RATE, "-ac", 2, "pipe:1")
    a = samples(ffmpeg(*out, "-map", "0:a:0", *pcm_args))
    b = samples(ffmpeg(*inc, "-map", "0:a:0", *pcm_args))
    if len(a) < 2 or len(b) < 2:
        raise FFmpegError("empty audio slice")
    a_l, a_r = _warp(a, frames, stopping=True)
    b_l, b_r = _warp(b, frames, stopping=False)
    pcm = array("h", bytes(frames * 4))
    pcm[0::2] = array("h", [max(-32768, min(32767, int(x + y))) for x, y in zip(a_l, b_l, strict=True)])
    pcm[1::2] = array("h", [max(-32768, min(32767, int(x + y))) for x, y in zip(a_r, b_r, strict=True)])
    if sys.byteorder == "big":
        pcm.byteswap()
    with wave.open(str(dest), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())


def render_mix(
    kind: TransitionType,
    out_file: PathArg,
    out_end: float,
    in_file: PathArg,
    in_dur: float,
    fade: float,
    dest: Path,
    in_begin: float = 0.0,
) -> Mix:
    """Render a ``kind`` transition from the end of one file into the start of another.

    ``out_end`` is where the outgoing track should be gone; ``in_begin`` and
    ``in_dur`` bound the part of the incoming track that may be used.
    """
    n = mix_length(kind, fade, out_end, in_dur - in_begin)
    if n <= 0:
        raise FFmpegError("tracks are too short to mix")
    n = round(n * SAMPLE_RATE) / SAMPLE_RATE
    used = n * _TAPE_CONSUMED if kind is TransitionType.TAPE_STOP else n
    out, inc = slice_args(out_file, out_end - used, used), slice_args(in_file, in_begin, used)
    if kind is TransitionType.TAPE_STOP:
        _render_tape_stop(n, out, inc, dest)
    else:
        _render_graph(kind, n, out, inc, dest)
    return Mix(kind, dest, n, out_end - used, in_begin + used)
