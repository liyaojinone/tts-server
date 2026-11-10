from types import SimpleNamespace

import pytest

from app import postprocess


def params(speed: float = 1.0, pitch: float = 0.0, volume: float = 1.0):
    return SimpleNamespace(speed=speed, pitch=pitch, volume=volume)


def test_default_parameters_skip_postprocess():
    assert postprocess.resolve_postprocess(params()) is None
    assert postprocess.resolve_postprocess(None) is None


@pytest.mark.parametrize(
    ("speed", "expected"), [(0.6, 0.6), (1.5, 1.5), (5.0, 2.0), (0.1, 0.5)]
)
def test_speed_is_resolved_and_clamped(speed, expected):
    settings = postprocess.resolve_postprocess(params(speed=speed))
    assert settings is not None
    assert settings.speed == pytest.approx(expected)
    assert settings.is_noop is False


def test_pitch_and_volume_are_clamped():
    settings = postprocess.resolve_postprocess(params(pitch=-99, volume=9))
    assert settings is not None
    assert settings.pitch == pytest.approx(-12.0)
    assert settings.volume == pytest.approx(2.0)


def test_invalid_values_fall_back_to_defaults():
    assert postprocess.resolve_postprocess(params(speed=float("nan"))) is None
    assert postprocess.resolve_postprocess(params(pitch=float("inf"))) is None
    assert postprocess.resolve_postprocess(params(volume="loud")) is None


def test_settings_report_non_noop_for_single_change():
    assert postprocess.resolve_postprocess(params(volume=0.4)) is not None
    assert postprocess.resolve_postprocess(params(pitch=6)) is not None


def test_disable_flag_skips_postprocess(monkeypatch):
    monkeypatch.setenv("INDEXTTS_DISABLE_POSTPROCESS", "1")
    assert postprocess.resolve_postprocess(params(speed=0.6)) is None


def test_noop_apply_does_not_touch_missing_file(tmp_path):
    settings = postprocess.PostProcessSettings(speed=1.0, pitch=0.0, volume=1.0)
    target = tmp_path / "absent.wav"
    assert postprocess.apply_to_file(target, settings) == {
        "speed": 1.0,
        "pitch": 0.0,
        "volume": 1.0,
    }
    assert not target.exists()


def test_apply_changes_duration_pitch_and_gain(tmp_path):
    sf = pytest.importorskip("soundfile")
    np = pytest.importorskip("numpy")
    pytest.importorskip("librosa")

    sample_rate = 24000
    timeline = np.linspace(0, 1.0, sample_rate, endpoint=False, dtype="float32")
    tone = (0.3 * np.sin(2 * np.pi * 220 * timeline)).astype("float32")

    fast = tmp_path / "fast.wav"
    sf.write(str(fast), tone, sample_rate, subtype="PCM_16")
    postprocess.apply_to_file(fast, postprocess.PostProcessSettings(1.0, 0.0, 1.0))
    processed, sr = sf.read(str(fast), dtype="float32")
    assert sr == sample_rate

    fast = tmp_path / "fast.wav"
    sf.write(str(fast), tone, sample_rate, subtype="PCM_16")
    postprocess.apply_to_file(fast, postprocess.PostProcessSettings(2.0, 0.0, 1.0))
    sped, _ = sf.read(str(fast), dtype="float32")
    assert len(sped) == pytest.approx(len(tone) / 2, rel=0.05)

    loud = tmp_path / "loud.wav"
    sf.write(str(loud), tone, sample_rate, subtype="PCM_16")
    postprocess.apply_to_file(loud, postprocess.PostProcessSettings(1.0, 0.0, 0.4))
    quiet, _ = sf.read(str(loud), dtype="float32")
    clipped = len(quiet) - min(len(quiet), len(tone))
    assert clipped == 0
    assert float(np.max(np.abs(quiet))) == pytest.approx(float(np.max(np.abs(tone))) * 0.4, rel=0.05)
