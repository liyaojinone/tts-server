import asyncio
import json

import pytest
from fastapi.testclient import TestClient


def test_vae_offload_restores_cpu_after_encode_and_failed_decode():
    from types import SimpleNamespace
    from app.handler import install_vae_offload

    moved = []

    def decode():
        raise ValueError("decode failed")

    vae = SimpleNamespace(to=moved.append, encode=lambda: "encoded", decode=decode)
    assert install_vae_offload(SimpleNamespace(audio_vae=vae, device="cuda:0"))
    assert vae.encode() == "encoded"
    with pytest.raises(ValueError, match="decode failed"):
        vae.decode()
    assert moved == ["cpu", "cuda:0", "cpu", "cuda:0", "cpu"]


def test_voxcpm_app_exposes_protocol_routes():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    health = client.get("/v1/health")
    voices = client.get("/v1/voices")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert voices.status_code == 200
    # 零样本克隆模型没有内置说话人：列表只能由克隆档案构成，不能有占位音色。
    assert all(voice["voice_id"] != "voxcpm2-default" for voice in voices.json()["voices"])


def test_voxcpm_health_reports_versioned_model_id():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    health = client.get("/v1/health")

    assert health.status_code == 200
    assert health.json()["model"] == "VoxCPM2"
    assert health.json()["version"] == "voxcpm2"


def test_voxcpm_warmup_route_is_available_in_test_mode():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    warmup = client.post("/v1/warmup")

    assert warmup.status_code == 200
    assert warmup.json() == {"status": "ok", "mode": "test"}


def test_voxcpm_defers_checkpoint_validation_until_synthesis(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    (repo_dir / "src").mkdir(parents=True)
    model_dir = tmp_path / "voxcpm2"
    model_dir.mkdir()
    monkeypatch.setenv("VOXCPM_REPO_DIR", str(repo_dir))
    monkeypatch.setenv("VOXCPM_MODEL_DIR", str(model_dir))

    from app.handler import VoxCPMHandler

    handler = VoxCPMHandler()
    asyncio.run(handler.startup())
    # 懒加载（preload=false）时启动成功只代表进程可用，不代表权重已加载，health 不能报 ready。
    assert handler.ready is False


def test_voxcpm_rejects_checkpoint_bundle_for_another_architecture(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    model_dir = tmp_path / "model"
    (repo_dir / "src").mkdir(parents=True)
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"architecture": "voxcpm"}', encoding="utf-8")
    for filename in ["model.safetensors", "audiovae.pth", "tokenizer.json"]:
        (model_dir / filename).write_bytes(b"test")

    monkeypatch.setenv("VOXCPM_REPO_DIR", str(repo_dir))
    monkeypatch.setenv("VOXCPM_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("VOXCPM_PRELOAD_ON_STARTUP", "false")

    from app.handler import VoxCPMHandler

    handler = VoxCPMHandler()
    asyncio.run(handler.startup())
    with pytest.raises(ValueError, match="requires architecture 'voxcpm2'"):
        handler._ensure_model()


def test_voxcpm_clone_creates_reusable_voice_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("VOXCPM_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    clone_response = client.post(
        "/v1/clone",
        files={"audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "name": "voxcpm-demo",
            "text": "参考文本",
            "language": "zh",
            "emotion": "calm",
        },
    )

    assert clone_response.status_code == 200
    assert clone_response.json()["voice_id"] == "voxcpm-demo"

    voices_response = client.get("/v1/voices")
    assert voices_response.status_code == 200
    voice_ids = {voice["voice_id"] for voice in voices_response.json()["voices"]}
    assert "voxcpm-demo" in voice_ids


def test_voxcpm_design_creates_reusable_voice_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("VOXCPM_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    design_response = client.post(
        "/v1/design",
        json={
            "name": "warm-host",
            "parameters": {
                "instruction": "温柔、年轻、自然，适合播客旁白",
                "language": "zh",
                "emotion": "warm",
            },
        },
    )

    assert design_response.status_code == 200
    assert design_response.json()["voice_id"] == "warm-host"

    voices_response = client.get("/v1/voices")
    assert voices_response.status_code == 200
    voice_payload = {voice["voice_id"]: voice for voice in voices_response.json()["voices"]}
    assert "warm-host" in voice_payload
    assert "design" in voice_payload["warm-host"]["tags"]


def test_voxcpm_synthesize_test_mode_supports_instruction_only_voice_design():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    response = client.post(
        "/v1/synthesize",
        json={
            "text": "你好，这是 VoxCPM2 音色设计测试。",
            "voice_id": "voxcpm2-default",
            "language": "zh",
            "parameters": {
                "instruction": "年轻女声，轻快，带一点笑意",
                "extra": {"cfg_value": 2.5, "inference_timesteps": 12},
            },
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/wav")
    assert response.headers["x-debug-mode"] == "design"
    assert response.headers["x-debug-instruction-length"] == str(len("年轻女声，轻快，带一点笑意"))


def test_voxcpm_synthesize_uses_cloned_voice_profile_when_reference_is_omitted(tmp_path, monkeypatch):
    monkeypatch.setenv("VOXCPM_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    clone_response = client.post(
        "/v1/clone",
        files={"audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "name": "story-voice",
            "text": "这是克隆参考文本",
            "language": "zh",
            "emotion": "warm",
        },
    )
    assert clone_response.status_code == 200

    response = client.post(
        "/v1/synthesize",
        json={
            "text": "直接复用克隆音色。",
            "voice_id": "story-voice",
            "language": "zh",
            "parameters": {
                "instruction": "保持温暖和叙述感",
            },
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert response.headers["x-debug-mode"] == "clone"
    assert response.headers["x-debug-reference-audio"].endswith("reference.wav")
    assert response.headers["x-debug-prompt-text-source"] == "profile"


def test_voxcpm_synthesize_uses_designed_voice_profile_when_instruction_is_omitted(tmp_path, monkeypatch):
    monkeypatch.setenv("VOXCPM_PROFILE_DIR", str(tmp_path))

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    design_response = client.post(
        "/v1/design",
        json={
            "name": "calm-host",
            "parameters": {
                "instruction": "成熟男声，沉稳，适合新闻播报",
                "language": "zh",
            },
        },
    )
    assert design_response.status_code == 200

    response = client.post(
        "/v1/synthesize",
        json={
            "text": "直接使用已设计好的音色。",
            "voice_id": "calm-host",
            "language": "zh",
            "parameters": {},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert response.headers["x-debug-mode"] == "design"
    assert response.headers["x-debug-instruction-length"] == str(len("成熟男声，沉稳，适合新闻播报"))
    assert response.headers["x-debug-instruction-source"] == "profile"


def test_voxcpm_synthesize_forwards_seed_and_max_len_options():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        json={
            "text": "参数透传测试。",
            "voice_id": "voxcpm2-default",
            "language": "zh",
            "parameters": {
                "instruction": "温柔的女声",
                "extra": {"seed": 1234, "max_len": 2048},
            },
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    # extra 里的生成参数必须真的进 generate()，test_mode 用 debug 头证明透传成功
    assert response.headers["x-debug-seed"] == "1234"
    assert response.headers["x-debug-max-len"] == "2048"


def test_voxcpm_synthesize_strips_parentheses_before_prefix_instruction():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        json={
            "text": "你好。",
            "voice_id": "voxcpm2-default",
            "language": "zh",
            "parameters": {"instruction": "(温柔的女声)你好"},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert response.headers["x-debug-instruction-mode"] == "prefix"
    # 官方会先去掉描述自带的括号再拼 (描述)文本，长度按去括号后的文本算
    assert response.headers["x-debug-instruction-length"] == str(len("温柔的女声你好"))


def test_voxcpm_ultimate_cloning_requires_reference_audio():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        json={
            "text": "你好。",
            "voice_id": "voxcpm2-default",
            "language": "zh",
            "parameters": {"extra": {"use_prompt_as_reference": True}},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 400
    assert "use_prompt_as_reference requires reference audio" in response.json()["error"]["message"]


def test_voxcpm_ultimate_cloning_requires_prompt_text():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        files={"reference_audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "request": json.dumps(
                {
                    "text": "你好。",
                    "voice_id": "voxcpm2-default",
                    "language": "zh",
                    "parameters": {"extra": {"use_prompt_as_reference": True}},
                    "output": {"format": "wav"},
                }
            )
        },
    )

    assert response.status_code == 400
    assert "use_prompt_as_reference requires prompt_text" in response.json()["error"]["message"]


def test_voxcpm_ultimate_cloning_rejects_instruction():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        files={"reference_audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "request": json.dumps(
                {
                    "text": "你好。",
                    "voice_id": "voxcpm2-default",
                    "language": "zh",
                    "parameters": {
                        "instruction": "温柔的女声",
                        "reference_text": "参考音频的转写文本",
                        "extra": {"use_prompt_as_reference": True},
                    },
                    "output": {"format": "wav"},
                }
            )
        },
    )

    assert response.status_code == 400
    assert "instruction cannot be combined with use_prompt_as_reference" in response.json()["error"]["message"]


def test_voxcpm_ultimate_cloning_uses_prompt_text_mode():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        files={"reference_audio": ("ref.wav", b"RIFFdemo", "audio/wav")},
        data={
            "request": json.dumps(
                {
                    "text": "你好。",
                    "voice_id": "voxcpm2-default",
                    "language": "zh",
                    "parameters": {
                        "reference_text": "参考音频的转写文本",
                        "extra": {"use_prompt_as_reference": True},
                    },
                    "output": {"format": "wav"},
                }
            )
        },
    )

    assert response.status_code == 200
    assert response.headers["x-debug-mode"] == "clone"
    assert response.headers["x-debug-instruction-mode"] == "prompt-text"


def test_voxcpm_synthesize_test_mode_reports_native_48khz_sample_rate():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    response = client.post(
        "/v1/synthesize",
        json={
            "text": "采样率测试。",
            "voice_id": "voxcpm2-default",
            "language": "zh",
            "parameters": {"instruction": "温柔的女声"},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    # 客户端不指定 sample_rate 时按 VoxCPM2 原生的 48kHz 兜底，而不是旧的 32kHz
    assert response.headers["x-sample-rate"] == "48000"
    assert response.headers["x-audio-duration"] == "1.0"


def test_voxcpm_startup_preloads_model_when_not_in_test_mode(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    model_dir = tmp_path / "model"
    (repo_dir / "src").mkdir(parents=True)
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"architecture": "voxcpm2"}', encoding="utf-8")
    for filename in ["model.safetensors", "audiovae.pth", "tokenizer.json"]:
        (model_dir / filename).write_bytes(b"test")

    monkeypatch.setenv("VOXCPM_REPO_DIR", str(repo_dir))
    monkeypatch.setenv("VOXCPM_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("VOXCPM_PRELOAD_ON_STARTUP", "true")

    from app import handler as handler_module

    preload_calls = {"count": 0}

    def fake_ensure_model(self):
        preload_calls["count"] += 1
        self.model = object()
        self.ready = True
        self.last_error = None
        return self.model

    monkeypatch.setattr(handler_module.VoxCPMHandler, "_ensure_model", fake_ensure_model)

    app = __import__("app.main", fromlist=["create_app"]).create_app(test_mode=False)

    with TestClient(app) as client:
        health = client.get("/v1/health")

    assert preload_calls["count"] == 1
    assert health.status_code == 200
    assert health.json()["ready"] is True


def test_voxcpm_health_reports_not_ready_until_model_is_loaded(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    (repo_dir / "src").mkdir(parents=True)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    monkeypatch.setenv("VOXCPM_REPO_DIR", str(repo_dir))
    monkeypatch.setenv("VOXCPM_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("VOXCPM_PRELOAD_ON_STARTUP", "false")

    from app.main import create_app

    with TestClient(create_app(test_mode=False)) as client:
        health = client.get("/v1/health")

    # 启动成功但权重未加载：health 不能报告 ready，否则客户端会直接合成并触发冷加载超时。
    assert health.status_code == 200
    assert health.json()["ready"] is False
    assert "last_error" not in health.json()


def test_voxcpm_warmup_marks_ready_after_model_is_loaded(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    (repo_dir / "src").mkdir(parents=True)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    monkeypatch.setenv("VOXCPM_REPO_DIR", str(repo_dir))
    monkeypatch.setenv("VOXCPM_MODEL_DIR", str(model_dir))
    monkeypatch.setenv("VOXCPM_PRELOAD_ON_STARTUP", "false")

    from app import handler as handler_module

    load_calls = {"count": 0}

    def fake_ensure_model(self):
        load_calls["count"] += 1
        self.model = object()
        self.ready = True
        self.last_error = None
        return self.model

    monkeypatch.setattr(handler_module.VoxCPMHandler, "_ensure_model", fake_ensure_model)

    from app.main import create_app

    with TestClient(create_app(test_mode=False)) as client:
        before = client.get("/v1/health")
        warmup = client.post("/v1/warmup")
        after = client.get("/v1/health")

    assert before.json()["ready"] is False
    assert warmup.status_code == 200
    assert load_calls["count"] == 1
    assert after.json()["ready"] is True
