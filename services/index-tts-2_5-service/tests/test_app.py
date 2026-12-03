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
