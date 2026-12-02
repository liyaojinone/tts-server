from fastapi.testclient import TestClient

from app.handler import resolve_lang
from app.main import create_app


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
