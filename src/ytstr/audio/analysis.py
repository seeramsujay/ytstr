"""Measure the energy around a track boundary and pick a transition for it."""

from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from operator import mul

from ytstr.audio.ffmpeg import PathArg, ffmpeg, samples, slice_args
from ytstr.core.types import TransitionType

WINDOW_S = 5.0

_RATE = 22050
_BLOCK = _RATE // 2  # 500 ms

# One mono decode, split into full band / bass / treble. The gentle single-pole
# filters are deliberate: the thresholds below were tuned against that slope.
_GRAPH = (
    f"[0:a:0]aresample={_RATE},aformat=sample_fmts=fltp:channel_layouts=mono,asplit=3[x][y][z];"
    "[y]lowpass=f=250:p=1[l];[z]highpass=f=2000:p=1[h];[x][l][h]amerge=inputs=3[m]"
)


@dataclass(frozen=True)
class Features:
    """RMS energies in 16-bit sample units; variance is of the 500 ms RMS values."""

    rms: float
    bass: float
    treble: float
    variance: float

    @property
    def unevenness(self) -> float:
        """Variance relative to loudness, so quiet and loud tracks compare fairly."""
        return self.variance / (self.rms**2) if self.rms else 0.0

    @property
    def bass_share(self) -> float:
        return self.bass / self.rms if self.rms else 0.0

    @property
    def tilt(self) -> float:
        """Bass-to-treble balance."""
        return max(self.bass / max(self.treble, 1.0), 0.1)


def _mean_square(values) -> float:
    return sum(map(mul, values, values)) / len(values) if len(values) else 0.0


def analyze(path: PathArg, start: float, length: float = WINDOW_S) -> Features:
    """Measure ``length`` seconds of ``path`` from ``start``."""
    raw = ffmpeg(
        *slice_args(path, start, length), "-filter_complex", _GRAPH, "-map", "[m]", "-f", "s16le", "pipe:1"
    )  # fmt: skip
    pcm = samples(raw)
    full, bass, treble = pcm[0::3], pcm[1::3], pcm[2::3]
    blocks = [sqrt(_mean_square(full[i : i + _BLOCK])) for i in range(0, len(full), _BLOCK)]
    mean = sum(blocks) / len(blocks) if blocks else 0.0
    variance = sum((b - mean) ** 2 for b in blocks) / len(blocks) if blocks else 0.0
    return Features(sqrt(_mean_square(full)), sqrt(_mean_square(bass)), sqrt(_mean_square(treble)), variance)


def _ratio(a: float, b: float) -> float:
    """How many times larger the bigger value is than the smaller."""
    return max(a, b) / max(min(a, b), 1e-9)


def choose_transition(a: Features, b: Features) -> TransitionType:
    """Pick a transition from outgoing tail ``a`` into incoming head ``b``."""
    if a.rms < 1.0 or b.rms < 1.0:
        return TransitionType.FADE
    if a.rms < b.rms * 0.25:  # outgoing has all but ended: nothing to blend
        return TransitionType.CUT_IN
    if b.rms > a.rms * 1.8:  # energy surge
        return TransitionType.RISE
    if a.rms > b.rms * 3.0 or _ratio(a.tilt, b.tilt) > 2.5:  # would clash
        return TransitionType.TAPE_STOP
    if a.bass_share > 0.40 and b.bass_share > 0.40:  # two basslines turn to mud
        return TransitionType.BASS_SWAP
    if a.treble > a.bass * 1.8 and a.bass > 0:
        return TransitionType.FILTER_WASH
    if a.unevenness > 0.4:  # erratic ending
        return TransitionType.MELT
    if a.unevenness < 0.08 and b.unevenness < 0.08:  # two steady grooves
        return TransitionType.BLEND
    return TransitionType.FADE
