import asyncio

from fastapi.testclient import TestClient


def test_indextts_app_exposes_protocol_routes():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    health = client.get("/v1/health")
    voices = client.get("/v1/voices")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert voices.status_code == 200
    # 零样本克隆模型没有内置说话人：列表只能由克隆档案构成，不能有占位音色。
    assert all(voice["voice_id"] != "index-default" for voice in voices.json()["voices"])


def test_indextts_clone_creates_reusable_voice_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("INDEXTTS_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    clone_response = client.post(
        "/v1/clone",
        files={"audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "name": "index-demo",
            "text": "参考文本",
            "language": "zh",
            "emotion": "calm",
        },
    )

    assert clone_response.status_code == 200
    assert clone_response.json()["voice_id"] == "index-demo"

    voices_response = client.get("/v1/voices")
    assert voices_response.status_code == 200
    voice_ids = {voice["voice_id"] for voice in voices_response.json()["voices"]}
    assert "index-demo" in voice_ids


def test_indextts_synthesize_test_mode_returns_audio():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    response = client.post(
        "/v1/synthesize",
        json={
            "text": "你好",
            "voice_id": "index-default",
            "language": "zh",
            "parameters": {
                "reference_audio": r"E:/AiModel/bobogen-server/models/index-tts/repo/examples/voice_01.wav",
                "reference_text": "这是参考文本",
                "speed": 1.0,
            },
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/wav")


def test_indextts_synthesize_uses_cloned_voice_profile_when_reference_is_omitted(tmp_path, monkeypatch):
    monkeypatch.setenv("INDEXTTS_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    clone_response = client.post(
        "/v1/clone",
        files={"audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "name": "index-story",
            "text": "参考文本",
            "language": "zh",
            "emotion": "warm",
        },
    )
    assert clone_response.status_code == 200

    synth_response = client.post(
        "/v1/synthesize",
        json={
            "text": "直接使用已注册的 IndexTTS 音色。",
            "voice_id": "index-story",
            "language": "zh",
            "parameters": {},
            "output": {"format": "wav"},
        },
    )

    assert synth_response.status_code == 200
    assert synth_response.headers["content-type"].startswith("audio/wav")


def test_indextts_synthesize_accepts_independent_emotion_reference_audio():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    response = client.post(
        "/v1/synthesize",
        data={
            "request": """{
                "text": "你好，这是独立情感参考测试。",
                "voice_id": "index-default",
                "language": "zh",
                "parameters": {
                    "reference_text": "主参考文本",
                    "extra": {
                        "emotion_reference_audio": "E:/AiModel/tts/emotion.wav"
                    }
                },
                "output": {"format": "wav"}
            }""",
        },
        files={
            "reference_audio": ("speaker.wav", b"RIFFspeaker", "audio/wav"),
            "emotion_reference_audio": ("emotion.wav", b"RIFFemotion", "audio/wav"),
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/wav")
    assert response.headers["x-debug-reference-audio"].endswith(".wav")
    assert response.headers["x-debug-emotion-reference-audio"].endswith(".wav")


def test_indextts_startup_preloads_model_when_not_in_test_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("INDEXTTS_REPO_DIR", str(tmp_path / "repo"))
    monkeypatch.setenv("INDEXTTS_MODEL_DIR", str(tmp_path / "checkpoints"))
    monkeypatch.setenv("INDEXTTS_PRELOAD_ON_STARTUP", "true")
    (tmp_path / "repo").mkdir()
    (tmp_path / "checkpoints").mkdir()

    from app import handler as handler_module

    preload_calls = {"count": 0}

    def fake_ensure_tts(self):
        preload_calls["count"] += 1
        self.tts = object()
        self.ready = True
        self.last_error = None
        return self.tts

    monkeypatch.setattr(handler_module.IndexTTSHandler, "_ensure_tts", fake_ensure_tts)

    app = __import__("app.main", fromlist=["create_app"]).create_app(test_mode=False)

    with TestClient(app) as client:
        health = client.get("/v1/health")

    assert preload_calls["count"] == 1
    assert health.status_code == 200
    assert health.json()["ready"] is True


def test_indextts_startup_reports_not_ready_until_model_loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("INDEXTTS_PRELOAD_ON_STARTUP", raising=False)
    monkeypatch.setenv("INDEXTTS_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("INDEXTTS_OUTPUT_DIR", str(tmp_path / "outputs"))

    from app import handler as handler_module

    handler = handler_module.IndexTTSHandler()
    asyncio.run(handler.startup())

    # 目录存在只代表具备加载条件；懒加载模式下启动完成不代表权重可用。
    assert handler.ready is False
    health = asyncio.run(handler.health())
    assert health["ready"] is False


def test_indextts_warmup_marks_ready_after_model_loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("INDEXTTS_PRELOAD_ON_STARTUP", raising=False)
    monkeypatch.setenv("INDEXTTS_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("INDEXTTS_OUTPUT_DIR", str(tmp_path / "outputs"))

    from app import handler as handler_module

    load_calls = {"count": 0}

    def fake_ensure_tts(self):
        load_calls["count"] += 1
        self.tts = object()
        self.last_error = None
        return self.tts

    monkeypatch.setattr(handler_module.IndexTTSHandler, "_ensure_tts", fake_ensure_tts)

    handler = handler_module.IndexTTSHandler()
    asyncio.run(handler.startup())
    assert handler.ready is False

    result = asyncio.run(handler.warmup())

    assert result == {"status": "ready", "model": "IndexTTS2"}
    assert load_calls["count"] == 1
    assert asyncio.run(handler.health())["ready"] is True


def _fake_handler_with_emotion_model():
    from types import SimpleNamespace

    from app import handler as handler_module

    moved = []

    class FakeEmotionModel:
        def to(self, device):
            moved.append(device)
            return self

    handler = handler_module.IndexTTSHandler(test_mode=True)
    handler.tts = SimpleNamespace(qwen_emo=SimpleNamespace(model=FakeEmotionModel()))
    return handler, moved


def test_indextts_releases_emotion_classifier_on_small_vram(monkeypatch):
    monkeypatch.delenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", raising=False)
    monkeypatch.setenv("INDEXTTS_VRAM_PROFILE", "low")
    handler, moved = _fake_handler_with_emotion_model()

    handler._release_emotion_classifier()

    assert moved == ["cpu"]


def test_indextts_keeps_emotion_classifier_on_large_vram(monkeypatch):
    monkeypatch.delenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", raising=False)
    monkeypatch.setenv("INDEXTTS_VRAM_PROFILE", "full")
    handler, moved = _fake_handler_with_emotion_model()

    handler._release_emotion_classifier()

    assert moved == [], "8GB 以上显存应保持官方原始行为"


def test_indextts_keeps_emotion_classifier_on_gpu_when_opted_out(monkeypatch):
    monkeypatch.setenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", "true")
    handler, moved = _fake_handler_with_emotion_model()

    handler._release_emotion_classifier()

    assert moved == []


def test_indextts_release_emotion_classifier_tolerates_missing_model(monkeypatch):
    from types import SimpleNamespace

    from app import handler as handler_module

    monkeypatch.delenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", raising=False)
    handler = handler_module.IndexTTSHandler(test_mode=True)
    handler.tts = SimpleNamespace()

    handler._release_emotion_classifier()

def _write_wav(path, seconds, sample_rate=22050):
    import numpy as np
    import wave

    frames = int(seconds * sample_rate)
    samples = (np.sin(np.linspace(0, 2 * np.pi * 440, frames)) * 12000).astype(np.int16)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(samples.tobytes())


def test_indextts_trims_overlong_reference_audio(tmp_path):
    import pytest

    pytest.importorskip("librosa")
    from app.handler import limit_reference_audio

    source = tmp_path / "long.wav"
    _write_wav(source, 12.0)

    trimmed_path, cleanup_path = limit_reference_audio(str(source), 8.0)
    try:
        assert trimmed_path != str(source)
        assert cleanup_path == trimmed_path
        import soundfile as sf

        assert sf.info(trimmed_path).duration <= 8.05
    finally:
        if cleanup_path:
            import os

            os.unlink(cleanup_path)


def test_indextts_keeps_short_reference_audio_untouched(tmp_path):
    import pytest

    pytest.importorskip("librosa")
    from app.handler import limit_reference_audio

    source = tmp_path / "short.wav"
    _write_wav(source, 4.0)

    resolved, cleanup_path = limit_reference_audio(str(source), 8.0)

    assert resolved == str(source)
    assert cleanup_path is None


def test_indextts_reference_limit_reads_environment(monkeypatch):
    from app import handler as handler_module

    monkeypatch.delenv("INDEXTTS_MAX_REFERENCE_SECONDS", raising=False)
    assert handler_module.resolve_max_reference_seconds() == handler_module.DEFAULT_MAX_REFERENCE_SECONDS

    monkeypatch.setenv("INDEXTTS_MAX_REFERENCE_SECONDS", "5")
    assert handler_module.resolve_max_reference_seconds() == 5.0

    monkeypatch.setenv("INDEXTTS_MAX_REFERENCE_SECONDS", "not-a-number")
    assert handler_module.resolve_max_reference_seconds() == handler_module.DEFAULT_MAX_REFERENCE_SECONDS

    monkeypatch.setenv("INDEXTTS_MAX_REFERENCE_SECONDS", "0")
    assert handler_module.resolve_max_reference_seconds() == 0.0


def test_indextts_passes_undecodable_reference_through(tmp_path):
    from app.handler import limit_reference_audio

    source = tmp_path / "broken.wav"
    source.write_bytes(b"not-audio")

    resolved, cleanup_path = limit_reference_audio(str(source), 8.0)

    assert resolved == str(source)
    assert cleanup_path is None

def test_normalize_request_glossary_filters_empty_entries_and_truncates():
    from app.handler import MAX_REQUEST_GLOSSARY_TERMS, normalize_request_glossary

    normalized = normalize_request_glossary(
        {
            " 重庆 ": " CHONG2QING4 ",
            "哪吒": {"zh": "NE2ZHA1", "en": "   "},
            "": "KONG1",
            "空": "   ",
        }
    )

    assert normalized == {"重庆": "CHONG2QING4", "哪吒": {"zh": "NE2ZHA1"}}
    assert normalize_request_glossary(None) == {}
    assert normalize_request_glossary(["重庆"]) == {}

    oversized = {f"术语{i}": f"CI2{i}" for i in range(MAX_REQUEST_GLOSSARY_TERMS + 20)}
    assert len(normalize_request_glossary(oversized)) == MAX_REQUEST_GLOSSARY_TERMS


def test_request_glossary_merges_then_restores_normalizer_terms():
    from app.handler import request_glossary

    class FakeNormalizer:
        def __init__(self):
            self.term_glossary = {"原有术语": "YUAN2YOU3"}

    class FakeTts:
        def __init__(self):
            self.normalizer = FakeNormalizer()

    tts = FakeTts()
    with request_glossary(tts, {"重庆": "CHONG2QING4"}):
        assert tts.normalizer.term_glossary == {
            "原有术语": "YUAN2YOU3",
            "重庆": "CHONG2QING4",
        }
    assert tts.normalizer.term_glossary == {"原有术语": "YUAN2YOU3"}

    # 空词表不碰引擎状态；没有 normalizer 的引擎直接放行，不阻断合成。
    with request_glossary(tts, {}):
        assert tts.normalizer.term_glossary == {"原有术语": "YUAN2YOU3"}
    with request_glossary(object(), {"重庆": "CHONG2QING4"}):
        pass


def test_indextts_synthesize_applies_request_glossary_only_during_infer(tmp_path, monkeypatch):
    import wave

    from app import handler as handler_module

    def write_silence(path):
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\x00\x00" * 1600)

    reference_path = tmp_path / "reference.wav"
    write_silence(reference_path)

    captured = {}

    class FakeTts:
        def __init__(self):
            self.normalizer = type("FakeNormalizer", (), {})()
            self.normalizer.term_glossary = {"原有术语": "YUAN2YOU3"}

        def infer(self, **kwargs):
            captured["kwargs"] = kwargs
            captured["glossary_during_infer"] = dict(self.normalizer.term_glossary)
            write_silence(kwargs["output_path"])

    fake_tts = FakeTts()
    monkeypatch.setattr(handler_module.IndexTTSHandler, "_ensure_tts", lambda self: fake_tts)
    monkeypatch.setattr(handler_module, "limit_reference_audio", lambda path, max_seconds: (path, None))

    from app.main import create_app

    with TestClient(create_app(test_mode=False)) as client:
        response = client.post(
            "/v1/synthesize",
            json={
                "text": "重庆的雨。",
                "voice_id": "index-default",
                "language": "zh",
                "parameters": {
                    "reference_audio": str(reference_path),
                    "extra": {"glossary": {"重庆": "CHONG2QING4", "空": "  "}},
                },
                "output": {"format": "wav"},
            },
        )

    assert response.status_code == 200
    # 术语表只能出现在引擎 normalizer 上，不能被 **extra 当成采样参数传给 infer。
    assert "glossary" not in captured["kwargs"]
    assert captured["kwargs"]["text"] == "重庆的雨。"
    assert captured["glossary_during_infer"] == {"原有术语": "YUAN2YOU3", "重庆": "CHONG2QING4"}
    assert fake_tts.normalizer.term_glossary == {"原有术语": "YUAN2YOU3"}
