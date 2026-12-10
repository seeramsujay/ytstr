"""The ffmpeg-native transition layer: what it picks, and that splices are seamless."""

import shutil
import subprocess
import wave
from array import array

import pytest

from ytstr.audio.analysis import Features, analyze, choose_transition
from ytstr.audio.ffmpeg import FFmpegError, probe_duration
from ytstr.audio.mix import mix_length, render_mix
from ytstr.core.types import TransitionType

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


def feat(rms=1000.0, bass=300.0, treble=300.0, variance=0.0):
    return Features(rms, bass, treble, variance)


STEADY, WOBBLY = 0.0, 0.5 * 1000**2


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (feat(rms=0), feat(), TransitionType.FADE),
        (feat(rms=200), feat(), TransitionType.CUT_IN),
        (feat(rms=500), feat(), TransitionType.RISE),
        (feat(rms=4000), feat(), TransitionType.TAPE_STOP),
        (feat(bass=300), feat(bass=900), TransitionType.TAPE_STOP),
        (feat(bass=600), feat(bass=600), TransitionType.BASS_SWAP),
        (feat(treble=700), feat(treble=700), TransitionType.FILTER_WASH),
        (feat(variance=WOBBLY), feat(), TransitionType.MELT),
        (feat(variance=STEADY), feat(variance=STEADY), TransitionType.BLEND),
        (feat(variance=WOBBLY / 4), feat(), TransitionType.FADE),
    ],
)
def test_every_transition_is_reachable(a, b, expected):
    assert choose_transition(a, b) is expected


def test_mix_never_uses_more_than_half_of_a_track():
    assert mix_length(TransitionType.BLEND, 3.0, 200, 8) == 4
    assert mix_length(TransitionType.FADE, 3.0, 200, 200) == 3
    assert mix_length(TransitionType.FADE, 3.0, 0, 200) == 0


@pytest.fixture(scope="module")
def tone(tmp_path_factory):
    """Factory for constant-level noise files."""
    root = tmp_path_factory.mktemp("tones")

    def make(name, seconds=30, filters="anoisesrc=a=0.2:c=pink:r=48000:seed=7"):
        path = root / f"{name}.wav"
        if not path.exists():
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", filters, "-t", str(seconds), "-ac", "2", path],
                check=True,
            )
        return path

    return make


def rms(pcm):
    return (sum(v * v for v in pcm) / max(len(pcm), 1)) ** 0.5


def read_wav(path):
    with wave.open(str(path)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (48000, 2, 2)
        return array("h", w.readframes(w.getnframes()))


@needs_ffmpeg
@pytest.mark.parametrize("kind", list(TransitionType))
def test_render_has_exact_length_and_unity_gain_at_both_splices(kind, tone, tmp_path):
    a, b = tone("a"), tone("b", filters="anoisesrc=a=0.2:c=pink:r=48000:seed=9")
    mix = render_mix(kind, a, 30.0, b, 30.0, 3.0, tmp_path / "mix.wav")
    pcm = read_wav(mix.path)
    assert len(pcm) == round(mix.length * 48000) * 2
    assert 0 < mix.in_start <= 10.0
    assert 20.0 <= mix.out_start < 30.0

    # The first and last moments must match the files they are spliced to.
    n = 2 * min(2400, len(pcm) // 20)  # up to 50 ms
    src_a, src_b = read_wav(a), read_wav(b)
    at_a, at_b = round(mix.out_start * 48000) * 2, round(mix.in_start * 48000) * 2
    assert rms(pcm[:n]) == pytest.approx(rms(src_a[at_a - n : at_a + n]), rel=0.5)
    assert rms(pcm[-n:]) == pytest.approx(rms(src_b[at_b - n : at_b + n]), rel=0.5)


@needs_ffmpeg
def test_equal_power_fade_keeps_level_through_the_middle(tone, tmp_path):
    a, b = tone("a"), tone("b", filters="anoisesrc=a=0.2:c=pink:r=48000:seed=9")
    mix = render_mix(TransitionType.FADE, a, 30.0, b, 30.0, 3.0, tmp_path / "mix.wav")
    pcm = read_wav(mix.path)
    mid = len(pcm) // 2 // 2 * 2
    assert rms(pcm[mid - 24000 : mid + 24000]) == pytest.approx(rms(read_wav(a)), rel=0.2)


@needs_ffmpeg
def test_analyze_separates_bass_from_treble(tone):
    low = analyze(tone("low", 6, "sine=f=80:r=48000"), 0)
    high = analyze(tone("high", 6, "sine=f=6000:r=48000"), 0)
    assert low.bass > low.treble * 5
    assert high.treble > high.bass * 5
    assert low.unevenness < 0.01


@needs_ffmpeg
def test_failures_are_reported(tmp_path):
    bad = tmp_path / "bad.opus"
    bad.write_bytes(b"not audio")
    with pytest.raises(FFmpegError):
        probe_duration(bad)
    with pytest.raises(FFmpegError):
        render_mix(TransitionType.FADE, bad, 10, bad, 10, 3, tmp_path / "x.wav")
