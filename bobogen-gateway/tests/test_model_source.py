import asyncio
import json
import os

from app.services.model_source import (
    ModelSourceConfig,
    ModelSourceConfigError,
    ModelSourceConfigStore,
)

DEFAULT_PIP_INDEX_URL = "https://mirrors.aliyun.com/pypi/simple/"


def test_source_config_is_disabled_by_default_and_persists_atomically(tmp_path):
    config_path = tmp_path / "runtime" / "model-source-config.json"
    store = ModelSourceConfigStore(config_path)

    assert store.get() == ModelSourceConfig()
    assert store.get().to_dict() == {
        "modelscope_enabled": False,
        "pip_mirror_enabled": False,
        "hf_endpoint": None,
        "modelscope_domain": None,
        "pip_index_url": None,
    }
    assert store.get().env_for("qwen3_asr_0_6b") == {}

    configured = store.update(
        {
            "modelscope_enabled": True,
            "pip_mirror_enabled": True,
            "hf_endpoint": "https://hf-mirror.com/",
            "modelscope_domain": "https://www.modelscope.cn/",
        }
    )

    assert configured.to_dict() == {
        "modelscope_enabled": True,
        "pip_mirror_enabled": True,
        "hf_endpoint": "https://hf-mirror.com",
        "modelscope_domain": "www.modelscope.cn",
        "pip_index_url": DEFAULT_PIP_INDEX_URL,
    }
    assert config_path.exists()
    # 新写入不再输出旧字段 enabled。
    assert "enabled" not in json.loads(config_path.read_text(encoding="utf-8"))
    assert store.get().env_for("qwen3_asr_0_6b") == {
        "HF_ENDPOINT": "https://hf-mirror.com",
        "QWEN3_ASR_HF_ENDPOINT": "https://hf-mirror.com",
        "PIP_INDEX_URL": DEFAULT_PIP_INDEX_URL,
    }
    assert store.get().env_for("campplus_speaker_diarization") == {
        "MODELSCOPE_DOMAIN": "www.modelscope.cn",
        "PIP_INDEX_URL": DEFAULT_PIP_INDEX_URL,
    }

    reloaded = ModelSourceConfigStore(config_path)
    assert reloaded.get() == configured


def test_two_switches_are_independent(tmp_path):
    store = ModelSourceConfigStore(tmp_path / "source.json")

    only_pip = store.update({"modelscope_enabled": True, "pip_mirror_enabled": True})
    assert only_pip.modelscope_enabled is True and only_pip.pip_mirror_enabled is True

    # 只关模型镜像：pip 镜像与它的地址保持不变。
    ms_off = store.update({"modelscope_enabled": False})
    assert ms_off.modelscope_enabled is False
    assert ms_off.pip_mirror_enabled is True
    assert ms_off.pip_index_url == DEFAULT_PIP_INDEX_URL
    assert ms_off.hf_endpoint is None
    assert ms_off.modelscope_domain is None
    assert ms_off.env_for("qwen3_asr_0_6b") == {"PIP_INDEX_URL": DEFAULT_PIP_INDEX_URL}
    assert ms_off.env_for("campplus_speaker_diarization") == {"PIP_INDEX_URL": DEFAULT_PIP_INDEX_URL}
    assert ms_off.has_mirror_endpoints is False

    # 再把模型镜像打开、只关 pip：模型侧照旧生效。
    ms_on = store.update({"modelscope_enabled": True, "pip_mirror_enabled": False})
    assert ms_on.modelscope_enabled is True
    assert ms_on.pip_mirror_enabled is False
    assert ms_on.pip_index_url is None
    assert ms_on.has_mirror_endpoints is True
    assert ms_on.env_for("qwen3_asr_0_6b") == {
        "HF_ENDPOINT": "https://hf-mirror.com",
        "QWEN3_ASR_HF_ENDPOINT": "https://hf-mirror.com",
    }


def test_legacy_enabled_field_drives_both_switches():
    # 旧配置文件只有 enabled：两个新开关都取它的值。
    enabled = ModelSourceConfig.from_mapping({"enabled": True})
    assert enabled.modelscope_enabled is True
    assert enabled.pip_mirror_enabled is True
    assert enabled.hf_endpoint == "https://hf-mirror.com"
    assert enabled.modelscope_domain == "www.modelscope.cn"
    assert enabled.pip_index_url == DEFAULT_PIP_INDEX_URL

    disabled = ModelSourceConfig.from_mapping({"enabled": False})
    assert disabled.modelscope_enabled is False
    assert disabled.pip_mirror_enabled is False
    assert disabled.env_for("qwen3_asr_0_6b") == {}

    # 显式新字段优先于旧字段。
    mixed = ModelSourceConfig.from_mapping({"enabled": True, "pip_mirror_enabled": False})
    assert mixed.modelscope_enabled is True
    assert mixed.pip_mirror_enabled is False


def test_legacy_enabled_can_still_be_written_through_store(tmp_path):
    # 旧前端只提交一个总开关时按「两个开关同值」处理。
    store = ModelSourceConfigStore(tmp_path / "source.json")
    config = store.update({"enabled": True})
    assert config.modelscope_enabled is True and config.pip_mirror_enabled is True
    assert config.hf_endpoint == "https://hf-mirror.com"

    off = store.update({"enabled": False})
    assert off.modelscope_enabled is False and off.pip_mirror_enabled is False


def test_from_mapping_enabled_without_endpoint_uses_default_mirror():
    # 产品只暴露开关：打开时不再要求调用方填写地址，缺省即走内置镜像。
    config = ModelSourceConfig.from_mapping({"modelscope_enabled": True, "pip_mirror_enabled": True})
    assert config.hf_endpoint == "https://hf-mirror.com"
    assert config.modelscope_domain == "www.modelscope.cn"
    assert config.pip_index_url == DEFAULT_PIP_INDEX_URL

    empty = ModelSourceConfig.from_mapping(
        {"modelscope_enabled": True, "pip_mirror_enabled": True, "hf_endpoint": None}
    )
    assert empty.hf_endpoint == "https://hf-mirror.com"

    off = ModelSourceConfig.from_mapping({})
    assert off.hf_endpoint is None
    assert off.modelscope_domain is None
    assert off.pip_index_url is None


def test_from_mapping_custom_endpoint_still_respected():
    config = ModelSourceConfig.from_mapping(
        {
            "modelscope_enabled": True,
            "pip_mirror_enabled": True,
            "hf_endpoint": "https://mirror.example.com/",
            "modelscope_domain": "https://www.modelscope.cn/",
            "pip_index_url": "https://pypi.example.com/simple/",
        }
    )

    assert config.hf_endpoint == "https://mirror.example.com"
    assert config.modelscope_domain == "www.modelscope.cn"
    assert config.pip_index_url == "https://pypi.example.com/simple/"


def test_from_mapping_rejects_invalid_pip_index_url():
    try:
        ModelSourceConfig.from_mapping(
            {"pip_mirror_enabled": True, "pip_index_url": "mirrors.example.com/simple"}
        )
    except ModelSourceConfigError as exc:
        assert "pip_index_url" in str(exc)
    else:
        raise AssertionError("expected pip_index_url validation to fail")


def test_from_mapping_rejects_non_boolean_switch():
    for payload in (
        {"modelscope_enabled": "yes"},
        {"pip_mirror_enabled": 1},
        {"enabled": "on"},
    ):
        try:
            ModelSourceConfig.from_mapping(payload)
        except ModelSourceConfigError:
            continue
        raise AssertionError(f"expected validation to fail: {payload}")


def test_env_for_includes_pip_index_url():
    config = ModelSourceConfig.from_mapping({"modelscope_enabled": True, "pip_mirror_enabled": True})

    # pip 镜像与模型平台无关：连只用 ModelScope 的 campplus 也要带上。
    env = config.env_for("campplus_speaker_diarization")
    assert env["PIP_INDEX_URL"] == DEFAULT_PIP_INDEX_URL
    assert env["MODELSCOPE_DOMAIN"] == "www.modelscope.cn"
    assert "HF_ENDPOINT" not in env

    assert ModelSourceConfig().env_for("campplus_speaker_diarization") == {}


def test_env_for_modelscope_off_leaves_huggingface_on_official_source():
    config = ModelSourceConfig.from_mapping({"modelscope_enabled": False, "pip_mirror_enabled": True})

    for model_id in ("qwen3_asr_0_6b", "campplus_speaker_diarization"):
        env = config.env_for(model_id)
        assert "HF_ENDPOINT" not in env
        assert "MODELSCOPE_DOMAIN" not in env
        assert "QWEN3_ASR_HF_ENDPOINT" not in env
        assert env == {"PIP_INDEX_URL": DEFAULT_PIP_INDEX_URL}


def test_model_source_config_does_not_change_existing_process_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_ENDPOINT", "https://existing.example.com")
    store = ModelSourceConfigStore(tmp_path / "source.json")
    store.update({"modelscope_enabled": True, "hf_endpoint": "https://hf-mirror.com"})

    assert os.environ["HF_ENDPOINT"] == "https://existing.example.com"


def test_process_scoped_model_source_env_is_applied_when_launching(tmp_path, monkeypatch):
    from app.schemas.provider import CapabilityConfig, NetworkConfig, ProviderConfig, RuntimeConfig
    import app.services.process_manager as process_manager_module
    from app.services.process_manager import ProcessManager

    provider = ProviderConfig(
        provider_id="source-provider",
        model_id="qwen3_asr_0_6b",
        provider_type="qwen3-asr",
        display_name="Source Provider",
        enabled=True,
        runtime=RuntimeConfig(
            root_dir=str(tmp_path),
            cwd=str(tmp_path),
            command=["python", "service.py"],
            env={},
            startup_timeout_ms=1000,
            request_timeout_ms=1000,
            idle_shutdown_seconds=0,
        ),
        network=NetworkConfig(
            host="127.0.0.1",
            port=5110,
            base_url="http://127.0.0.1:5110",
            healthcheck_path="/health",
        ),
        capabilities=CapabilityConfig(voices=False, synthesize=False, clone=False, stream=False),
    )
    store = ModelSourceConfigStore(tmp_path / "source.json")
    store.update({"modelscope_enabled": True, "pip_mirror_enabled": True})
    popen_args = {}

    class FakeProcess:
        pid = 4321

    def fake_popen(command, cwd, env, stdout, stderr):
        popen_args.update({"env": env})
        return FakeProcess()

    monkeypatch.setattr(process_manager_module, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(process_manager_module.subprocess, "Popen", fake_popen)

    manager = ProcessManager({provider.provider_id: provider}, source_config_store=store)
    assert asyncio.run(manager._launch_process(provider)) == 4321
    assert popen_args["env"]["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert popen_args["env"]["QWEN3_ASR_HF_ENDPOINT"] == "https://hf-mirror.com"
    assert popen_args["env"]["PIP_INDEX_URL"] == DEFAULT_PIP_INDEX_URL
