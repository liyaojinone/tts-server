from fastapi.testclient import TestClient

from app.handler import persist_uploaded_reference, resolve_qwen_language
from app.main import create_app


def test_health_and_voices():
    with TestClient(create_app(test_mode=True)) as client:
        res = client.get("/v1/health")
        assert res.status_code == 200
        body = res.json()
        assert body["model"] == "Qwen3-TTS 0.6B"
        assert body["ready"] is True

        voices = client.get("/v1/voices")
        assert voices.status_code == 200
        assert "voices" in voices.json()


def test_language_mapping():
    assert resolve_qwen_language("zh-CN") == "Chinese"
    assert resolve_qwen_language("en-US") == "English"
    assert resolve_qwen_language("ja") == "Japanese"
    assert resolve_qwen_language(None) == "Chinese"


def test_synthesize_requires_reference_audio():
    client = TestClient(create_app(test_mode=True))
    res = client.post(
        "/v1/synthesize",
        json={
            "text": "你好，测试 Qwen3-TTS。",
            "voice_id": "qwen3-default",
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
            "text": "你好，测试 Qwen3-TTS 克隆。",
            "voice_id": "qwen3-default",
            "language": "zh-CN",
            "parameters": {"reference_audio": "dummy.wav", "reference_text": "参考文本"},
            "output": {"format": "wav"},
        },
    )
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("audio/wav")
    assert res.headers["x-qwen3tts-lang"] == "Chinese"


def test_persist_uploaded_reference_stable_path(tmp_path):
    raw = b"RIFF0000WAVEfmt qwen3-ref"
    assert persist_uploaded_reference(raw, ".wav", tmp_path) == persist_uploaded_reference(raw, ".wav", tmp_path)
