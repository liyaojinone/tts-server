from fastapi.testclient import TestClient

from app.handler import persist_uploaded_reference, resolve_lang
from app.main import create_app
from app.runtime_tuning import install_prompt_lru_cache


def test_health_and_voices():
    with TestClient(create_app(test_mode=True)) as client:
        res = client.get("/v1/health")
        assert res.status_code == 200
        body = res.json()
        assert body["model"] == "IndexTTS-2.5"
        assert body["ready"] is True

        voices = client.get("/v1/voices")
        assert voices.status_code == 200
        assert "voices" in voices.json()


def test_resolve_lang_mapping():
    assert resolve_lang("zh-CN") == "ZH"
    assert resolve_lang("en-US") == "EN"
    assert resolve_lang("ja") == "JA"
    assert resolve_lang("jp") == "JA"
    assert resolve_lang("es") == "ES"
    assert resolve_lang("ar") == "AR"
    assert resolve_lang(None) == "ZH"


def test_synthesize_requires_reference_audio():
    client = TestClient(create_app(test_mode=True))
    res = client.post(
        "/v1/synthesize",
        json={
            "text": "你好，测试 IndexTTS 2.5。",
            "voice_id": "index-default",
            "language": "zh",
            "parameters": {},
            "output": {"format": "wav"},
        },
    )
    assert res.status_code == 400


def test_synthesize_with_reference_audio_in_test_mode():
    client = TestClient(create_app(test_mode=True))
    res = client.post(
        "/v1/synthesize",
        json={
            "text": "Hello IndexTTS 2.5",
            "voice_id": "index-default",
            "language": "en-US",
            "parameters": {"reference_audio": "dummy.wav"},
            "output": {"format": "wav"},
        },
    )
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("audio/wav")
    assert res.headers["x-indextts-lang"] == "EN"


def test_persist_uploaded_reference_stable_path(tmp_path):
    raw = b"RIFF0000WAVEfmt test-audio-bytes"
    p1 = persist_uploaded_reference(raw, ".wav", tmp_path)
    p2 = persist_uploaded_reference(raw, ".wav", tmp_path)
    p3 = persist_uploaded_reference(b"RIFF0000WAVEfmt another-speaker", ".wav", tmp_path)
    assert p1 == p2
    assert p1 != p3


def test_prompt_lru_cache_multi_speaker_hit():
    class FakeTTS:
        def __init__(self):
            self.device = "cpu"
            self.cache_spk_audio_prompt = None
            self.cache_spk_cond = None
            self.cache_s2mel_style = None
            self.cache_s2mel_prompt = None
            self.cache_mel = None
            self.cache_emo_audio_prompt = None
            self.cache_emo_cond = None
            self.spk_encodes = 0
            self.emo_encodes = 0

        def infer(self, spk_audio_prompt, text, output_path, emo_audio_prompt=None, **kwargs):
            if emo_audio_prompt is None:
                emo_audio_prompt = spk_audio_prompt
            if self.cache_spk_cond is None or self.cache_spk_audio_prompt != spk_audio_prompt:
                self.spk_encodes += 1
                self.cache_spk_audio_prompt = spk_audio_prompt
                self.cache_spk_cond = f"spk:{spk_audio_prompt}"
                self.cache_s2mel_style = f"style:{spk_audio_prompt}"
                self.cache_s2mel_prompt = f"prompt:{spk_audio_prompt}"
                self.cache_mel = f"mel:{spk_audio_prompt}"
            if self.cache_emo_cond is None or self.cache_emo_audio_prompt != emo_audio_prompt:
                self.emo_encodes += 1
                self.cache_emo_audio_prompt = emo_audio_prompt
                self.cache_emo_cond = f"emo:{emo_audio_prompt}"
            return output_path

    tts = FakeTTS()
    info = install_prompt_lru_cache(tts, max_entries=8)
    assert info == {"max_entries": 8}

    # 角色 A、B 交替调用 4 次（含重复传入同路径 emo_audio_prompt）
    tts.infer(spk_audio_prompt="a.wav", text="1", output_path="1.wav", emo_audio_prompt="a.wav")
    tts.infer(spk_audio_prompt="b.wav", text="2", output_path="2.wav", emo_audio_prompt="b.wav")
    tts.infer(spk_audio_prompt="a.wav", text="3", output_path="3.wav", emo_audio_prompt="a.wav")
    tts.infer(spk_audio_prompt="b.wav", text="4", output_path="4.wav", emo_audio_prompt="b.wav")

    # 每个角色仅编码 1 次；第二次命中 LRU 时直接复用 spk_cond 给 emo_cond，不再重编码
    assert tts.spk_encodes == 2
    assert tts.emo_encodes == 2


def _setup_fake_indextts(monkeypatch, tmp_path, *, qwen_present):
    import sys
    import types

    from app import handler as handler_module

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    model_dir = tmp_path / "checkpoints"
    model_dir.mkdir()
    if qwen_present:
        qwen_dir = model_dir / "qwen0.6bemo4-merge"
        qwen_dir.mkdir()
        (qwen_dir / "config.json").write_text("{}", encoding="utf-8")
        (qwen_dir / "model.safetensors").write_bytes(b"weights")
    monkeypatch.setattr(handler_module, "INDEXTTS_REPO_DIR", repo_dir)
    monkeypatch.setattr(handler_module, "INDEXTTS_MODEL_DIR", model_dir)
    monkeypatch.setenv("INDEXTTS_25_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("INDEXTTS_25_OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(handler_module, "offload_emotion_model", lambda tts: True)
    monkeypatch.setattr(handler_module, "apply_runtime_tuning", lambda tts: {"profile": "test"})

    captured = {}

    class FakeTTS:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.qwen_emo = types.SimpleNamespace(model=object()) if kwargs.get("use_qwen_emo") else None
            self.infer_called = False

        def infer(self, **kwargs):
            self.infer_called = True
            if kwargs.get("use_emo_text") and self.qwen_emo is None:
                raise RuntimeError(
                    "use_emo_text=True requires QwenEmotion, but it was not loaded at init "
                    "(use_qwen_emo=False). Re-construct IndexTTS2 with use_qwen_emo=True."
                )
            return None

    module = types.ModuleType("indextts.infer_v2_5")
    module.IndexTTS2 = FakeTTS
    package = types.ModuleType("indextts")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "indextts", package)
    monkeypatch.setitem(sys.modules, "indextts.infer_v2_5", module)
    return handler_module, captured


def test_ensure_tts_enables_qwen_emotion_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("INDEXTTS_USE_QWEN_EMO", raising=False)
    handler_module, captured = _setup_fake_indextts(monkeypatch, tmp_path, qwen_present=True)

    handler = handler_module.IndexTTS25Handler()
    tts = handler._ensure_tts()

    assert captured["use_qwen_emo"] is True
    assert tts.qwen_emo is not None
    assert handler.qwen_emotion_loaded is True


def test_ensure_tts_can_disable_qwen_emotion_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("INDEXTTS_USE_QWEN_EMO", "false")
    handler_module, captured = _setup_fake_indextts(monkeypatch, tmp_path, qwen_present=True)

    handler = handler_module.IndexTTS25Handler()
    tts = handler._ensure_tts()

    assert captured["use_qwen_emo"] is False
    assert tts.qwen_emo is None
    assert handler.qwen_emotion_loaded is False


def test_ensure_tts_without_qwen_weights_still_starts(monkeypatch, tmp_path):
    monkeypatch.delenv("INDEXTTS_USE_QWEN_EMO", raising=False)
    handler_module, captured = _setup_fake_indextts(monkeypatch, tmp_path, qwen_present=False)

    handler = handler_module.IndexTTS25Handler()
    tts = handler._ensure_tts()

    assert captured["use_qwen_emo"] is False
    assert tts.qwen_emo is None
    assert handler.qwen_emotion_loaded is False


def test_synthesize_prompt_emotion_without_qwen_weights_returns_actionable_error(monkeypatch, tmp_path):
    import asyncio

    import pytest

    from bobogen_protocol.models import SynthesizeRequest

    monkeypatch.delenv("INDEXTTS_USE_QWEN_EMO", raising=False)
    handler_module, _ = _setup_fake_indextts(monkeypatch, tmp_path, qwen_present=False)
    handler = handler_module.IndexTTS25Handler()
    tts = handler._ensure_tts()
    request = SynthesizeRequest(
        text="你好，测试提示词情绪模式。",
        voice_id="index-default",
        language="zh",
        parameters={
            "reference_audio": str(tmp_path / "ref.wav"),
            "extra": {"use_emo_text": True, "emo_text": "低沉缓慢，带着不舍"},
        },
        output={"format": "wav"},
    )

    with pytest.raises(ValueError) as exc_info:
        asyncio.run(handler.synthesize(request))

    message = str(exc_info.value)
    assert "qwen0.6bemo4-merge" in message
    assert "重新安装或修复" in message
    assert tts.infer_called is False
