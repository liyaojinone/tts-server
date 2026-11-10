import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.emotion import (
    emotion_index,
    emotion_to_vector,
    normalize_vector,
    resolve_emotion_controls,
)


def _params(**overrides):
    base = {
        "emotion": None,
        "emotion_intensity": None,
        "instruction": None,
        "speed": 1.0,
        "pitch": 0.0,
        "volume": 1.0,
        "reference_audio": None,
        "reference_text": None,
        "extra": {},
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_emotion_labels_follow_official_vector_order():
    # [高兴, 愤怒, 悲伤, 恐惧, 反感, 低落, 惊讶, 自然]
    assert emotion_index("happy") == 0
    assert emotion_index("angry") == 1
    assert emotion_index("sad") == 2
    assert emotion_index("fearful") == 3
    assert emotion_index("disgusted") == 4
    assert emotion_index("melancholic") == 5
    assert emotion_index("surprised") == 6
    assert emotion_index("calm") == 7
    # 客户端 neutral 落到 calm 位，与引擎“无情感时默认 calm”一致
    assert emotion_index("neutral") == 7
    assert emotion_index("自然") == 7
    assert emotion_index("不知道") is None


def test_normalize_matches_official_bias_and_cap():
    assert normalize_vector(emotion_to_vector("happy")) == [0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    # neutral 走 calm 位，偏置 0.5625，未触及 0.8 上限
    vector = normalize_vector(emotion_to_vector("neutral"))
    assert vector[7] == pytest.approx(0.5625)
    assert sum(vector) <= 0.8


def test_resolve_preset_emotion_translates_to_vector():
    plan = resolve_emotion_controls(_params(emotion="happy"))
    assert plan["source"] == "emotion"
    assert plan["use_emo_text"] is False
    assert plan["emo_vector"][0] == pytest.approx(0.8)


def test_resolve_emotion_intensity_becomes_alpha():
    plan = resolve_emotion_controls(_params(emotion="sad", emotion_intensity=0.5))
    assert plan["emo_alpha"] == pytest.approx(0.5)
    assert plan["emo_vector"][2] == pytest.approx(0.8)


def test_resolve_instruction_uses_text_emotion():
    plan = resolve_emotion_controls(_params(instruction="用哽咽的声音说出这句话"))
    assert plan["source"] == "instruction"
    assert plan["use_emo_text"] is True
    assert plan["emo_text"] == "用哽咽的声音说出这句话"
    assert plan["emo_vector"] is None


def test_resolve_emotion_reference_wins_over_semantic_params():
    """参考音频模式：客户端会同时带 parameters.emotion 和模板化 instruction，
    此时必须让位给 emo_audio_prompt，否则引擎会丢弃情感参考音频。"""
    plan = resolve_emotion_controls(
        _params(emotion="happy", instruction="用高兴的语气说"),
        has_emotion_reference=True,
    )
    assert plan["source"] == "none"
    assert plan["emo_vector"] is None
    assert plan["use_emo_text"] is False


def test_resolve_defaults_alpha_by_implementation():
    """缺省强度按实现方式区分：参考音频档对齐官方 0.65，其余档维持 1.0。"""
    assert resolve_emotion_controls(
        _params(emotion="happy"), has_emotion_reference=True
    )["emo_alpha"] == pytest.approx(0.65)
    assert resolve_emotion_controls(_params(emotion="happy"))["emo_alpha"] == pytest.approx(1.0)
    assert resolve_emotion_controls(
        _params(), {"use_emo_text": True, "emo_text": "哽咽"}
    )["emo_alpha"] == pytest.approx(1.0)


def test_resolve_explicit_alpha_beats_default_for_reference():
    plan = resolve_emotion_controls(
        _params(emotion_intensity=0.9), has_emotion_reference=True
    )
    assert plan["emo_alpha"] == pytest.approx(0.9)


def test_resolve_explicit_vector_passes_through():
    plan = resolve_emotion_controls(_params(emotion="happy"), {"emo_vector": [0.1] * 8})
    assert plan["source"] == "extra.emo_vector"
    assert plan["emo_vector"] == [0.1] * 8


def test_resolve_ignores_unknown_emotion_label():
    plan = resolve_emotion_controls(_params(emotion="whatever"))
    assert plan["source"] == "none"
    assert plan["emo_vector"] is None


def _build_handler(monkeypatch, tmp_path):
    from app.handler import IndexTTSHandler

    monkeypatch.setenv("INDEXTTS_OUTPUT_DIR", str(tmp_path / "out"))
    handler = IndexTTSHandler(test_mode=False)
    captured = {}

    class FakeTTS:
        def infer(self, **kwargs):
            captured.update(kwargs)
            Path(kwargs["output_path"]).write_bytes(b"RIFFfake")

    monkeypatch.setattr(handler, "_ensure_tts", lambda: FakeTTS())
    return handler, captured


def _synthesize(handler, tmp_path, **parameters):
    from bobogen_protocol.models import OutputOptions, SynthesizeParameters, SynthesizeRequest

    reference = tmp_path / "ref.wav"
    reference.write_bytes(b"RIFF-not-decodable")
    payload = {"reference_audio": str(reference)}
    payload.update(parameters)
    request = SynthesizeRequest(
        text="你好",
        voice_id="index-default",
        parameters=SynthesizeParameters(**payload),
        output=OutputOptions(format="wav"),
    )
    return request


def test_handler_passes_translated_emotion_to_engine(monkeypatch, tmp_path):
    handler, captured = _build_handler(monkeypatch, tmp_path)
    request = _synthesize(handler, tmp_path, emotion="angry", emotion_intensity=1.0)

    result = asyncio.run(handler.synthesize(request))

    assert captured["emo_vector"][1] == pytest.approx(0.8)
    assert captured["use_emo_text"] is False
    assert captured["emo_text"] is None
    assert captured["emo_audio_prompt"] is None
    assert result["headers"]["X-Emotion-Source"] == "emotion"
    assert result["content"] == b"RIFFfake"


def test_handler_turns_instruction_into_text_emotion(monkeypatch, tmp_path):
    handler, captured = _build_handler(monkeypatch, tmp_path)
    request = _synthesize(handler, tmp_path, instruction="用颤抖的声音说")

    result = asyncio.run(handler.synthesize(request))

    assert captured["use_emo_text"] is True
    assert captured["emo_text"] == "用颤抖的声音说"
    assert result["headers"]["X-Emotion-Source"] == "instruction"


def test_handler_keeps_engine_defaults_without_emotion(monkeypatch, tmp_path):
    handler, captured = _build_handler(monkeypatch, tmp_path)
    request = _synthesize(handler, tmp_path)

    result = asyncio.run(handler.synthesize(request))

    assert captured["emo_vector"] is None
    assert captured["use_emo_text"] is False
    assert captured["emo_alpha"] == pytest.approx(1.0)
    assert result["headers"]["X-Emotion-Source"] == "none"
