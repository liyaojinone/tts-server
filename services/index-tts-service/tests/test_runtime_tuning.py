from types import SimpleNamespace
import sys

import pytest

torch = pytest.importorskip("torch")

from app import runtime_tuning

CUDA = torch.device("cuda:0")
CPU = torch.device("cpu")


class _FakeModel:
    def __init__(self):
        self.moved = []

    def to(self, device):
        self.moved.append(device)
        return self

    def __call__(self, **kwargs):
        raise AssertionError("搬移阶段不应触发前向")


class _FakeTensor:
    def __init__(self, device):
        self.device = device


def _tts(**overrides):
    base = {
        "semantic_model": _FakeModel(),
        "semantic_mean": _FakeTensor(CUDA),
        "semantic_std": _FakeTensor(CUDA),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_resolve_semantic_device_honors_explicit_env(monkeypatch):
    monkeypatch.setenv("INDEXTTS_SEMANTIC_DEVICE", "cpu")
    assert runtime_tuning.resolve_semantic_device() == "cpu"

    monkeypatch.setenv("INDEXTTS_SEMANTIC_DEVICE", "cuda")
    assert runtime_tuning.resolve_semantic_device() is None


def test_resolve_semantic_device_auto_follows_vram(monkeypatch):
    monkeypatch.delenv("INDEXTTS_SEMANTIC_DEVICE", raising=False)
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 6.0)
    assert runtime_tuning.resolve_semantic_device() == "cpu"

    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 24.0)
    assert runtime_tuning.resolve_semantic_device() is None


def test_offload_semantic_model_moves_module_and_patches_get_emb():
    tts = _tts()
    assert runtime_tuning.offload_semantic_model(tts, "cpu") is True
    assert tts.semantic_model.moved == ["cpu"]
    assert callable(tts.get_emb)


def test_offload_skips_when_model_already_on_cpu():
    tts = _tts(semantic_mean=_FakeTensor(CPU))
    assert runtime_tuning.offload_semantic_model(tts, "cpu") is False
    assert tts.semantic_model.moved == []
    assert not hasattr(tts, "get_emb")


def test_offload_skips_without_semantic_model():
    tts = SimpleNamespace()
    assert runtime_tuning.offload_semantic_model(tts, "cpu") is False


def test_offload_emotion_model_removes_dispatch_hook_before_moving(monkeypatch):
    monkeypatch.setenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", "0")
    model = _FakeModel()
    model.hf_device_map = {"": "cuda:0"}
    tts = _tts(qwen_emo=SimpleNamespace(model=model))
    removed = []
    monkeypatch.setitem(sys.modules, "accelerate.hooks", SimpleNamespace(
        remove_hook_from_module=lambda module, recurse: removed.append((module, recurse)),
    ))

    assert runtime_tuning.offload_emotion_model(tts) is True
    assert removed == [(model, True)]
    assert not hasattr(model, "hf_device_map")
    assert model.moved == ["cpu"]


def test_cfm_tuning_noop_without_env(monkeypatch):
    monkeypatch.delenv("INDEXTTS_CFM_STEPS", raising=False)
    monkeypatch.delenv("INDEXTTS_CFM_CFG", raising=False)
    cfm = SimpleNamespace(inference=lambda *a, **k: None)
    tts = SimpleNamespace(s2mel=SimpleNamespace(models={"cfm": cfm}))
    assert runtime_tuning.apply_cfm_tuning(tts) is None


def test_cfm_tuning_overrides_steps_and_cfg(monkeypatch):
    monkeypatch.setenv("INDEXTTS_CFM_STEPS", "12")
    monkeypatch.setenv("INDEXTTS_CFM_CFG", "0")
    calls = {}

    def original(mu, x_lens, prompt, style, f0, n_timesteps, temperature=1.0, inference_cfg_rate=0.5):
        calls.update(
            n_timesteps=n_timesteps,
            cfg=inference_cfg_rate,
            temperature=temperature,
        )
        return "done"

    cfm = SimpleNamespace(inference=original)
    tts = SimpleNamespace(s2mel=SimpleNamespace(models={"cfm": cfm}))

    applied = runtime_tuning.apply_cfm_tuning(tts)
    assert applied == {"steps": 12, "cfg": 0.0}
    assert cfm.inference(1, 2, 3, 4, 5, 25, inference_cfg_rate=0.7) == "done"
    assert calls == {"n_timesteps": 12, "cfg": 0.0, "temperature": 1.0}


def test_cfm_tuning_keeps_original_values_when_only_one_env(monkeypatch):
    monkeypatch.delenv("INDEXTTS_CFM_STEPS", raising=False)
    monkeypatch.setenv("INDEXTTS_CFM_CFG", "0.5")
    calls = {}

    def original(mu, x_lens, prompt, style, f0, n_timesteps, temperature=1.0, inference_cfg_rate=0.5):
        calls.update(n_timesteps=n_timesteps, cfg=inference_cfg_rate)

    cfm = SimpleNamespace(inference=original)
    tts = SimpleNamespace(s2mel=SimpleNamespace(models={"cfm": cfm}))

    runtime_tuning.apply_cfm_tuning(tts)
    cfm.inference(0, 0, 0, 0, 0, 25, inference_cfg_rate=0.7)
    assert calls == {"n_timesteps": 25, "cfg": 0.5}


def test_profile_low_below_8gib(monkeypatch):
    monkeypatch.delenv("INDEXTTS_VRAM_PROFILE", raising=False)
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 6.0)
    profile = runtime_tuning.resolve_profile()
    assert profile["profile"] == "low"
    assert profile["semantic_device"] == "cpu"
    assert profile["keep_emotion_on_gpu"] is False


@pytest.mark.parametrize("vram", [8.0, 12.0, 24.0])
def test_profile_full_at_8gib_and_above(monkeypatch, vram):
    monkeypatch.delenv("INDEXTTS_VRAM_PROFILE", raising=False)
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: vram)
    profile = runtime_tuning.resolve_profile()
    assert profile["profile"] == "full"
    assert profile["semantic_device"] is None
    assert profile["keep_emotion_on_gpu"] is True


def test_profile_env_override(monkeypatch):
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 6.0)
    monkeypatch.setenv("INDEXTTS_VRAM_PROFILE", "full")
    assert runtime_tuning.resolve_profile()["profile"] == "full"
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 24.0)
    monkeypatch.setenv("INDEXTTS_VRAM_PROFILE", "low")
    assert runtime_tuning.resolve_profile()["profile"] == "low"


def test_should_keep_emotion_model_env_overrides_profile(monkeypatch):
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 6.0)
    monkeypatch.setenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", "true")
    assert runtime_tuning.should_keep_emotion_model_on_gpu() is True
    monkeypatch.setenv("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU", "false")
    assert runtime_tuning.should_keep_emotion_model_on_gpu() is False


def test_apply_full_profile_leaves_model_untouched(monkeypatch):
    monkeypatch.delenv("INDEXTTS_VRAM_PROFILE", raising=False)
    monkeypatch.delenv("INDEXTTS_SEMANTIC_DEVICE", raising=False)
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 12.0)
    monkeypatch.setattr(runtime_tuning, "_free_vram_mib", lambda: 4096.0)
    tts = _tts()
    applied = runtime_tuning.apply(tts)
    assert applied["profile"] == "full"
    assert "semantic_device" not in applied
    assert tts.semantic_model.moved == []


def test_apply_low_profile_offloads_semantic_model(monkeypatch):
    monkeypatch.delenv("INDEXTTS_VRAM_PROFILE", raising=False)
    monkeypatch.delenv("INDEXTTS_SEMANTIC_DEVICE", raising=False)
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 6.0)
    tts = _tts()
    applied = runtime_tuning.apply(tts)
    assert applied["profile"] == "low"
    assert applied["semantic_device"] == "cpu"
    assert tts.semantic_model.moved == ["cpu"]


def test_apply_full_profile_falls_back_when_free_vram_is_tight(monkeypatch):
    monkeypatch.delenv("INDEXTTS_VRAM_PROFILE", raising=False)
    monkeypatch.delenv("INDEXTTS_SEMANTIC_DEVICE", raising=False)
    monkeypatch.setattr(runtime_tuning, "_total_vram_gib", lambda: 12.0)
    monkeypatch.setattr(runtime_tuning, "_free_vram_mib", lambda: 300.0)
    tts = _tts()
    applied = runtime_tuning.apply(tts)
    assert applied["profile"] == "full"
    assert applied["semantic_device"] == "cpu"
    assert applied["fallback"] == "low_free_vram"


