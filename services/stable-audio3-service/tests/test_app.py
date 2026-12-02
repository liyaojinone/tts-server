from fastapi.testclient import TestClient
import pytest


def test_quiet_output_is_boosted_without_exceeding_gain_cap():
    import numpy as np
    from app.handler import _apply_peak_normalize

    audio = np.array([-0.01, 0.01], dtype=np.float32)
    boosted, gain = _apply_peak_normalize(audio, target_dbfs=-1, max_gain_db=20)
    assert gain == pytest.approx(20)
    assert np.max(np.abs(boosted)) == pytest.approx(0.1)


@pytest.mark.parametrize("duration", [0.9, 2.2, 3.0])
def test_generation_uses_integer_condition_and_preserves_exact_duration(monkeypatch, duration):
    import math
    from types import SimpleNamespace
    import numpy as np
    from app.handler import StableAudio3Handler
    from bobogen_protocol.models import GenerateRequest

    calls = []

    def generate(**kwargs):
        calls.append(kwargs)
        return np.zeros((1, 2, int(kwargs["duration"] * 44100)), dtype=np.float32)

    handler = StableAudio3Handler()
    handler.test_mode = False
    monkeypatch.setattr(handler, "_load_model", lambda: SimpleNamespace(
        generate=generate, model=SimpleNamespace(sample_rate=44100)))
    handler.generate(GenerateRequest(
        model=handler.model_id, task="audio.generate", input={"prompt": "wooden door"},
        parameters={"duration": duration, "negative_prompt": "music"},
        output={"format": "wav", "sample_rate": 44100}))

    assert calls[0]["duration"] == duration
    assert calls[0]["conditioning"] == [{"prompt": "wooden door", "seconds_total": math.ceil(duration)}]
    assert calls[0]["negative_conditioning"] == [{"prompt": "music", "seconds_total": math.ceil(duration)}]


@pytest.mark.parametrize("model_name,revision", [
    ("small-sfx", "ae12755283df9d62ca39a9b050a39a0b607b8c20"),
    ("small-music", "0fef1392cd842149a2b6d445e181c97608faac06"),
    ("medium", "27b5a21b791b1b033d193a9e1e3ce78493f102f9"),
])
def test_stable_audio3_resolves_installed_snapshot_without_following_main(monkeypatch, tmp_path, model_name, revision):
    from app.handler import StableAudio3Handler, TOKENIZER_FILENAMES

    monkeypatch.delenv("STABLE_AUDIO3_MODEL_DIR", raising=False)
    monkeypatch.setenv("STABLE_AUDIO3_HF_REPO_ID", f"stabilityai/stable-audio-3-{model_name}")
    calls = []

    def download(**kwargs):
        calls.append(kwargs)
        return str(tmp_path / revision / kwargs["filename"])

    files = StableAudio3Handler()._resolve_model_files(download)

    assert files.checkpoint_path == tmp_path / revision / "model.safetensors"
    assert [call["filename"] for call in calls] == ["model_config.json", "model.safetensors", *TOKENIZER_FILENAMES]
    for call in calls:
        assert call["repo_id"] == f"stabilityai/stable-audio-3-{model_name}"
        assert call["revision"] == revision
        assert call["local_files_only"] is True


def test_stable_audio3_handler_uses_local_model_dir(monkeypatch, tmp_path):
    model_dir = tmp_path / "stable-audio-3-medium"
    tokenizer_dir = model_dir / "t5gemma-b-b-ul2"
    tokenizer_dir.mkdir(parents=True)
    for relative_path in [
        "model_config.json",
        "model.safetensors",
        "t5gemma-b-b-ul2/config.json",
        "t5gemma-b-b-ul2/generation_config.json",
        "t5gemma-b-b-ul2/model.safetensors",
        "t5gemma-b-b-ul2/special_tokens_map.json",
        "t5gemma-b-b-ul2/tokenizer.json",
        "t5gemma-b-b-ul2/tokenizer.model",
        "t5gemma-b-b-ul2/tokenizer_config.json",
    ]:
        (model_dir / relative_path).write_text("{}", encoding="utf-8")

    monkeypatch.setenv("STABLE_AUDIO3_MODEL_DIR", str(model_dir))

    from app.handler import StableAudio3Handler

    handler = StableAudio3Handler(test_mode=True)
    files = handler._resolve_model_files(lambda repo_id, filename: (_ for _ in ()).throw(AssertionError(filename)))

    assert files.config_path == model_dir / "model_config.json"
    assert files.checkpoint_path == model_dir / "model.safetensors"
    assert files.tokenizer_dir == tokenizer_dir


def test_stable_audio3_service_can_run_medium_model_from_env(monkeypatch):
    monkeypatch.setenv("STABLE_AUDIO3_MODEL_ID", "stable_audio_3_medium")
    monkeypatch.setenv("STABLE_AUDIO3_MODEL_NAME", "medium")
    monkeypatch.setenv("STABLE_AUDIO3_HF_REPO_ID", "stabilityai/stable-audio-3-medium")

    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    health = client.get("/v1/health")
    assert health.status_code == 200
    assert health.json()["model"] == "stable_audio_3_medium"
    assert health.json()["upstreamModel"] == "medium"
    assert health.json()["hfRepoId"] == "stabilityai/stable-audio-3-medium"

    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_medium",
            "task": "audio.generate",
            "input": {"prompt": "deep cinematic ambient drone"},
            "parameters": {"duration": 2, "seed": 1234},
            "output": {"format": "wav", "sample_rate": 44100},
        },
    )

    assert response.status_code == 200
    assert response.headers["x-model-id"] == "stable_audio_3_medium"
    assert response.content.startswith(b"RIFF")


def test_stable_audio3_service_health_and_test_mode_generation():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    health = client.get("/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["model"] == "stable_audio_3_small_sfx"

    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_small_sfx",
            "task": "audio.generate",
            "input": {"prompt": "short cinematic whoosh impact"},
            "parameters": {"duration": 2, "seed": 1234},
            "output": {"format": "wav", "sample_rate": 44100},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/wav")
    assert response.headers["x-model-id"] == "stable_audio_3_small_sfx"
    assert response.headers["x-task"] == "audio.generate"
    assert response.content.startswith(b"RIFF")


def test_stable_audio3_service_warmup_route_is_available_in_test_mode():
    from app.main import create_app

    client = TestClient(create_app(test_mode=True))
    warmup = client.post("/v1/warmup")

    assert warmup.status_code == 200
    assert warmup.json() == {"status": "ok", "mode": "test"}


def test_stable_audio3_service_rejects_unsupported_task():
    from app.main import create_app

    app = create_app(test_mode=True)
    client = TestClient(app)

    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_small_sfx",
            "task": "tts.speech",
            "input": {"text": "你好"},
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "UNSUPPORTED_TASK"


def test_stable_audio3_test_mode_logs_prompt_and_silent_audio(caplog):
    import logging

    from app.main import create_app

    caplog.set_level(logging.INFO, logger="stable_audio3.generate")

    app = create_app(test_mode=True)
    client = TestClient(app)

    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_small_sfx",
            "task": "audio.generate",
            "input": {"prompt": "short cinematic whoosh impact"},
            "parameters": {"duration": 1, "seed": 1234},
            "output": {"format": "wav", "sample_rate": 44100},
        },
    )

    assert response.status_code == 200
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "short cinematic whoosh impact" in messages
    assert "testMode" in messages
    assert "silent" in messages


def test_stable_audio3_rejects_non_finite_model_output():
    import numpy as np

    from app.handler import _encode_wav

    audio = np.full((1, 2, 100), np.nan, dtype=np.float32)

    try:
        _encode_wav(audio, 44100)
    except RuntimeError as exc:
        assert "non-finite" in str(exc)
    else:
        raise AssertionError("expected non-finite audio to be rejected")
