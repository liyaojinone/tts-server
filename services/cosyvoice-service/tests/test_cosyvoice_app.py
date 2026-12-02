import sys
import types
from pathlib import Path

from fastapi.testclient import TestClient


def test_cosyvoice_app_exposes_protocol_routes():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    health = client.get("/v1/health")
    voices = client.get("/v1/voices")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert voices.status_code == 200
    # 零样本克隆模型没有内置说话人：列表只能由克隆档案构成，不能有占位音色。
    assert all(voice["voice_id"] != "clone" for voice in voices.json()["voices"])


def test_cosyvoice_synthesize_test_mode_returns_audio():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    response = client.post(
        "/v1/synthesize",
        json={
            "text": "你好",
            "voice_id": "中文女",
            "language": "zh",
            "parameters": {"speed": 1.0},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/wav")


def test_cosyvoice_clone_creates_reusable_voice_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("COSYVOICE_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    clone_response = client.post(
        "/v1/clone",
        files={"audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "name": "cosy-demo",
            "text": "参考文本",
            "language": "zh",
            "emotion": "calm",
        },
    )

    assert clone_response.status_code == 200
    assert clone_response.json()["voice_id"] == "cosy-demo"

    voices_response = client.get("/v1/voices")
    assert voices_response.status_code == 200
    voice_ids = {voice["voice_id"] for voice in voices_response.json()["voices"]}
    assert "cosy-demo" in voice_ids


def test_cosyvoice_synthesize_uses_cloned_voice_profile_when_reference_is_omitted(tmp_path, monkeypatch):
    monkeypatch.setenv("COSYVOICE_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    clone_response = client.post(
        "/v1/clone",
        files={"audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "name": "cosy-story",
            "text": "参考文本",
            "language": "zh",
            "emotion": "warm",
        },
    )
    assert clone_response.status_code == 200

    synth_response = client.post(
        "/v1/synthesize",
        json={
            "text": "直接使用已注册的 CosyVoice 音色。",
            "voice_id": "cosy-story",
            "language": "zh",
            "parameters": {},
            "output": {"format": "wav"},
        },
    )

    assert synth_response.status_code == 200
    assert synth_response.headers["content-type"].startswith("audio/wav")


def test_cosyvoice_health_exposes_ready_field_in_test_mode():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    health = client.get("/v1/health")

    assert health.status_code == 200
    assert health.json()["ready"] is True


def test_cosyvoice_health_reports_not_ready_before_model_load(tmp_path, monkeypatch):
    monkeypatch.setenv("COSYVOICE_PROFILE_DIR", str(tmp_path / "profiles"))

    from app.main import create_app

    with TestClient(create_app(test_mode=False)) as client:
        health = client.get("/v1/health")

    # 非 test_mode 下没有 startup 预加载：进程健康但 zero_shot 权重未加载，不能报 ready。
    assert health.status_code == 200
    assert health.json()["model"] == "CosyVoice"
    assert health.json()["ready"] is False
    assert "last_error" not in health.json()


def test_cosyvoice_warmup_marks_health_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("COSYVOICE_PROFILE_DIR", str(tmp_path / "profiles"))

    from app import handler as handler_module

    loaded = {"count": 0}

    def fake_load_zero_shot_model(self):
        loaded["count"] += 1
        self.zero_shot_model = object()
        return self.zero_shot_model

    monkeypatch.setattr(handler_module.CosyVoiceHandler, "_load_zero_shot_model", fake_load_zero_shot_model)

    from app.main import create_app

    with TestClient(create_app(test_mode=False)) as client:
        before = client.get("/v1/health")
        warmup = client.post("/v1/warmup")
        after = client.get("/v1/health")

    assert before.json()["ready"] is False
    assert warmup.status_code == 200
    assert warmup.json()["status"] == "ready"
    assert loaded["count"] == 1
    assert after.json()["ready"] is True


def test_cosyvoice_synthesize_reports_audio_duration_header(tmp_path, monkeypatch):
    monkeypatch.setenv("COSYVOICE_PROFILE_DIR", str(tmp_path / "profiles"))

    class FakeTensor:
        def __init__(self, samples):
            self.shape = (1, samples)

    class FakeModel:
        def inference_zero_shot(self, text, prompt_text, reference_audio, stream=False, speed=1.0):
            yield {"tts_speech": FakeTensor(22050)}
            yield {"tts_speech": FakeTensor(11025)}

    # 本机未安装 torch/torchaudio，用假模块覆盖真实推理与落盘，只验证响应头契约。
    fake_torch = types.ModuleType("torch")
    fake_torch.concat = lambda chunks, dim=1: FakeTensor(sum(chunk.shape[1] for chunk in chunks))

    fake_torchaudio = types.ModuleType("torchaudio")
    saved = {}

    def fake_save(path, tensor, sample_rate, format=None):
        saved["sample_rate"] = sample_rate
        Path(path).write_bytes(b"RIFFfake")

    fake_torchaudio.save = fake_save

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torchaudio", fake_torchaudio)

    from app import handler as handler_module

    monkeypatch.setattr(handler_module.CosyVoiceHandler, "_load_zero_shot_model", lambda self: FakeModel())

    from app.main import create_app

    with TestClient(create_app(test_mode=False)) as client:
        response = client.post(
            "/v1/synthesize",
            json={
                "text": "时长测试",
                "voice_id": "clone",
                "language": "zh",
                "parameters": {"reference_audio": "reference.wav", "speed": 1.0},
                "output": {"format": "wav"},
            },
        )

    assert response.status_code == 200
    assert response.headers["x-sample-rate"] == "22050"
    # (22050 + 11025) / 22050 = 1.500 秒，与其他 service 一致保留三位小数。
    assert response.headers["x-audio-duration"] == "1.500"
    assert saved["sample_rate"] == 22050
