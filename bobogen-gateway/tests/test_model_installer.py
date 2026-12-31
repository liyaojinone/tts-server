import io
import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import REPO_ROOT
from app.routers.management import MODEL_CATALOG, _detect_model
from app.services.model_source import ModelSourceConfig
from app.services.model_installer import (
    MODEL_INSTALL_PLANS,
    InstallProgress,
    ModelInstallError,
    ModelInstaller,
    ModelInstallManager,
)


def _provision_venv_core_packages(venv_dir: Path) -> None:
    """模拟 pip 成功安装核心依赖后的 site-packages 布局。"""
    site_packages = venv_dir / "Lib" / "site-packages"
    (site_packages / "uvicorn").mkdir(parents=True, exist_ok=True)
    (site_packages / "fastapi").mkdir(parents=True, exist_ok=True)


def _create_ready_venv(venv_dir: Path) -> Path:
    python_exe = venv_dir / "Scripts/python.exe"
    python_exe.parent.mkdir(parents=True, exist_ok=True)
    python_exe.write_bytes(b"python")
    (venv_dir / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    _provision_venv_core_packages(venv_dir)
    return python_exe


def test_qwen3_install_plans_provision_weight_cache_resources():
    plan = MODEL_INSTALL_PLANS["qwen3_asr_0_6b"]
    assert plan["source"]["url"] == "https://github.com/QwenLM/Qwen3-ASR.git"
    assert plan["source"]["revision"] == "7c6daf77a2421100f5fb066495372c00129d39ff"
    assert "environment" in plan
    assert plan["environment"]["venv_dir"] == "services/qwen3-asr-service/.venv"
    assert plan["runtime"]["hf_repo_id"] == "Qwen/Qwen3-ASR-0.6B"

    # 权重原来由 provider 首次加载时才下载；现在预置到运行期使用的 HF 缓存
    weights = [resource for resource in plan["resources"] if resource["kind"] == "hf_snapshot_cache"]
    assert len(weights) == 1
    assert weights[0]["repo_id"] == "Qwen/Qwen3-ASR-0.6B"
    assert weights[0]["revision"] == "5eb144179a02acc5e5ba31e748d22b0cf3e303b0"
    assert weights[0]["cache_dir"] == "models/qwen3-asr/hf-home/hub"
    assert "modelscope" not in weights[0]

    large_plan = MODEL_INSTALL_PLANS["qwen3_asr_1_7b"]
    assert large_plan["environment"]["venv_dir"] == "services/qwen3-asr-service/.venv"
    assert large_plan["runtime"]["hf_repo_id"] == "Qwen/Qwen3-ASR-1.7B"
    large_weights = [
        resource for resource in large_plan["resources"] if resource["kind"] == "hf_snapshot_cache"
    ]
    assert [resource["repo_id"] for resource in large_weights] == ["Qwen/Qwen3-ASR-1.7B"]
    assert large_weights[0]["cache_dir"] == "models/qwen3-asr/hf-home/hub"

    aligner_plan = MODEL_INSTALL_PLANS["qwen3_forced_aligner_0_6b"]
    assert aligner_plan["source"]["url"] == "https://github.com/QwenLM/Qwen3-ASR.git"
    assert aligner_plan["environment"]["venv_dir"] == "services/qwen3-asr-service/.venv-aligner"
    aligner_weights = [
        resource
        for resource in aligner_plan["resources"]
        if resource["kind"] == "hf_snapshot_cache"
    ]
    assert len(aligner_weights) == 1
    assert aligner_weights[0]["repo_id"] == "Qwen/Qwen3-ForcedAligner-0.6B-hf"
    assert aligner_weights[0]["cache_dir"] == "models/qwen3-asr/hf-home/hub"
    assert "modelscope" not in aligner_weights[0]
    # R-44：pip 直接装 git+https 拉 transformers 主分支，弱网下必卡死且走不了镜像，
    # 已改为钉稳定版
    aligner_commands = [command[-1] for command in aligner_plan["environment"]["setup_commands"]]
    assert "transformers==5.22.2" in aligner_commands
    assert [item for item in aligner_commands if item.startswith("git+")] == []
    assert aligner_plan["runtime"]["hf_repo_id"] == "Qwen/Qwen3-ForcedAligner-0.6B-hf"

    assert "f5_tts" not in MODEL_INSTALL_PLANS


def test_voxcpm_install_plan_avoids_heavy_packages():
    plan = MODEL_INSTALL_PLANS["voxcpm2"]
    commands = plan["environment"]["setup_commands"]
    joined = " ".join(" ".join(command) for command in commands)
    assert "models/voxcpm/repo" in joined and "--no-deps" in joined
    assert "gradio" not in joined
    assert "torchcodec" not in joined
    assert "funasr" not in joined
    for dependency in ("transformers", "einops", "inflect", "wetext", "modelscope"):
        assert dependency in joined
    assert plan["installation_marker"].endswith("voxcpm2.json")


def test_stable_audio_install_plans_provision_environment_and_receipts():
    expected = {
        "stable_audio_3_small_sfx": (
            "stabilityai/stable-audio-3-small-sfx",
            "ae12755283df9d62ca39a9b050a39a0b607b8c20",
        ),
        "stable_audio_3_small_music": (
            "stabilityai/stable-audio-3-small-music",
            "0fef1392cd842149a2b6d445e181c97608faac06",
        ),
        "stable_audio_3_medium": (
            "stabilityai/stable-audio-3-medium",
            "27b5a21b791b1b033d193a9e1e3ce78493f102f9",
        ),
    }
    for model_id, (repo_id, revision) in expected.items():
        plan = MODEL_INSTALL_PLANS[model_id]
        assert plan["environment"]["venv_dir"] == "services/stable-audio3-service/.venv"
        assert plan["installation_marker"] == f"runtime/model-install-state/{model_id}.json"

        weights = [resource for resource in plan["resources"] if resource["kind"] == "hf_snapshot_cache"]
        assert len(weights) == 1
        assert weights[0]["repo_id"] == repo_id
        assert weights[0]["revision"] == revision
        assert weights[0]["cache_dir"] == "models/stable-audio-3/hf-home/hub"

        commands = " ".join(" ".join(command) for command in plan["environment"]["setup_commands"])
        assert "models/stable-audio-3/repo" in commands
        assert "services/stable-audio3-service" in commands
        assert "torch==2.7.1" in commands
        assert "download.pytorch.org/whl/cu128" in commands
        # ui/lora 是官方可选组（gradio/pytorch_lightning），不应进入安装清单
        assert "gradio" not in commands


def _register_single_resource_plan(monkeypatch, model_id: str) -> None:
    """注册一个只含单个资源的临时安装计划，便于精确断言重试次数。"""

    from app.services import model_installer as installer_module

    monkeypatch.setitem(
        installer_module.MODEL_INSTALL_PLANS,
        model_id,
        {
            "environment": {"venv_dir": "services/retry-test/.venv", "setup_commands": []},
            "installation_marker": f"runtime/model-install-state/{model_id}.json",
            "resources": [{"kind": "hf_snapshot_cache", "repo_id": "example/repo"}],
        },
    )


def test_resource_download_retries_transient_failures(tmp_path, monkeypatch):
    from app.services import model_installer as installer_module

    monkeypatch.setattr(installer_module, "RESOURCE_DOWNLOAD_RETRY_DELAY_SECONDS", 0)
    _register_single_resource_plan(monkeypatch, "retry_success_model")

    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(
        installer, "_ensure_environment", lambda env_config, progress: tmp_path / "python.exe"
    )
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)
    monkeypatch.setattr(installer, "_write_installation_marker", lambda *args, **kwargs: None)

    attempts = {"count": 0}

    def flaky_download(resource, progress):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise ModelInstallError("SSL: UNEXPECTED_EOF_WHILE_READING")

    monkeypatch.setattr(installer, "_download_resource", flaky_download)

    events = []
    installer.run({"id": "retry_success_model", "required_paths": []}, "download", events.append)

    assert attempts["count"] == 3
    retry_messages = [event.message for event in events if "自动重试" in event.message]
    assert len(retry_messages) == 2
    assert any(event.step == "done" for event in events)


def test_resource_download_stops_retrying_and_raises(tmp_path, monkeypatch):
    from app.services import model_installer as installer_module

    monkeypatch.setattr(installer_module, "RESOURCE_DOWNLOAD_RETRY_DELAY_SECONDS", 0)
    _register_single_resource_plan(monkeypatch, "retry_failure_model")

    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(
        installer, "_ensure_environment", lambda env_config, progress: tmp_path / "python.exe"
    )
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)

    attempts = {"count": 0}

    def always_failing(resource, progress):
        attempts["count"] += 1
        raise ModelInstallError("boom")

    monkeypatch.setattr(installer, "_download_resource", always_failing)

    with pytest.raises(ModelInstallError, match="boom"):
        installer.run({"id": "retry_failure_model", "required_paths": []}, "download", lambda event: None)

    assert attempts["count"] == installer_module.RESOURCE_DOWNLOAD_ATTEMPTS


def test_resource_download_does_not_retry_authentication_errors(tmp_path, monkeypatch):
    """gated/无效令牌属于确定性失败：不重试，立即失败并提示用户。"""

    from app.services import model_installer as installer_module

    monkeypatch.setattr(installer_module, "RESOURCE_DOWNLOAD_RETRY_DELAY_SECONDS", 0)
    _register_single_resource_plan(monkeypatch, "gated_auth_model")
    monkeypatch.setattr(installer_module, "requires_huggingface_token", lambda model_id: True)

    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(
        installer, "_ensure_environment", lambda env_config, progress: tmp_path / "python.exe"
    )
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)

    attempts = {"count": 0}

    def gated_failure(resource, progress):
        attempts["count"] += 1
        raise ModelInstallError(
            "401 Client Error. Cannot access gated repo for url "
            "https://huggingface.co/stabilityai/stable-audio-3-small-sfx/resolve/x/.gitattributes"
        )

    monkeypatch.setattr(installer, "_download_resource", gated_failure)

    events = []
    with pytest.raises(ModelInstallError) as excinfo:
        installer.run({"id": "gated_auth_model", "required_paths": []}, "download", events.append)

    assert attempts["count"] == 1, "认证类错误不应进入重试循环"
    assert not any("自动重试" in event.message for event in events)
    assert "受限（gated）模型" in str(excinfo.value)


def test_install_disables_huggingface_xet_by_default(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(
        installer, "_ensure_environment", lambda env_config, progress: tmp_path / "python.exe"
    )
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)
    monkeypatch.setattr(installer, "_download_resource", lambda *args, **kwargs: None)
    monkeypatch.setattr(installer, "_write_installation_marker", lambda *args, **kwargs: None)

    monkeypatch.delenv("HF_HUB_DISABLE_XET", raising=False)
    installer.run(
        {"id": "stable_audio_3_small_sfx", "required_paths": []}, "download", lambda event: None
    )
    assert os.environ["HF_HUB_DISABLE_XET"] == "1"

    # 显式设置时不被覆盖
    monkeypatch.setenv("HF_HUB_DISABLE_XET", "0")
    installer.run(
        {"id": "stable_audio_3_small_sfx", "required_paths": []}, "download", lambda event: None
    )
    assert os.environ["HF_HUB_DISABLE_XET"] == "0"


def test_gated_model_download_failure_mentions_license_and_token(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(
        installer, "_ensure_environment", lambda env_config, progress: tmp_path / "python.exe"
    )
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)
    monkeypatch.setattr(installer, "_write_installation_marker", lambda *args, **kwargs: None)

    def failing_download(resource, progress):
        raise ModelInstallError("401 Client Error: Unauthorized")

    monkeypatch.setattr(installer, "_download_resource", failing_download)

    with pytest.raises(ModelInstallError) as excinfo:
        installer.run(
            {"id": "stable_audio_3_small_sfx", "required_paths": []},
            "download",
            lambda event: None,
        )

    message = str(excinfo.value)
    assert "gated" in message
    assert "Token" in message


def test_indextts_install_plan_provisions_environment_and_runtime_weights():
    plan = MODEL_INSTALL_PLANS["index_tts_2"]
    assert plan["environment"]["venv_dir"] == "services/index-tts-service/.venv"
    assert plan["installation_marker"].endswith("runtime/model-install-state/index_tts_2.json")

    commands = " ".join(" ".join(command) for command in plan["environment"]["setup_commands"])
    assert "models/index-tts/repo" in commands
    assert "bobogen-protocol" in commands
    assert "bobogen-service-kit" in commands
    assert "services/index-tts-service" in commands
    assert "download.pytorch.org/whl/cu128" in commands
    assert "deepspeed" not in commands

    main = next(
        resource
        for resource in plan["resources"]
        if resource.get("repo_id") == "IndexTeam/IndexTTS-2"
    )
    assert main["kind"] == "hf_snapshot_local"
    assert main["target"] == "models/index-tts/checkpoints"

    # 官方运行时另外下载的附属权重必须预置到项目内缓存
    cached = {
        resource["repo_id"]: resource
        for resource in plan["resources"]
        if resource["kind"] == "hf_snapshot_cache"
    }
    assert set(cached) == {
        "facebook/w2v-bert-2.0",
        "amphion/MaskGCT",
        "funasr/campplus",
        "nvidia/bigvgan_v2_22khz_80band_256x",
    }
    assert {resource["cache_dir"] for resource in cached.values()} == {
        "models/index-tts/hf-home/hub"
    }
    assert cached["amphion/MaskGCT"]["allow_patterns"] == ["semantic_codec/*"]
    # w2v-bert 需要权重本体（语义模型 from_pretrained），不能只取 json；
    # 但要排掉运行期用不到的 conformer_shaw.pt
    assert cached["facebook/w2v-bert-2.0"]["allow_patterns"] == ["*.json", "model.safetensors"]
    # 附属权重同样锁定 revision，保证可重复安装
    assert all(isinstance(resource.get("revision"), str) for resource in cached.values())


def test_hf_snapshot_cache_writes_main_ref_for_pinned_revision(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(installer, "_hf_module", lambda: (None, lambda **kwargs: None))
    monkeypatch.setattr(installer, "_hf_repo_total_bytes", lambda resource: None)

    revision = "da985ba0987f70aaeb84a80f2851cfac8c697a7b"
    installer._download_hf_snapshot_cache(
        {
            "kind": "hf_snapshot_cache",
            "repo_id": "facebook/w2v-bert-2.0",
            "revision": revision,
            "cache_dir": "models/index-tts/hf-home/hub",
        },
        lambda event: None,
    )

    ref = tmp_path / "models/index-tts/hf-home/hub/models--facebook--w2v-bert-2.0/refs/main"
    assert ref.read_text(encoding="utf-8") == revision

    # 非 commit 形式的 revision（如 tag）不写 main 引用，避免指向错误版本
    installer._write_hf_main_ref(
        tmp_path / "models/index-tts/hf-home/hub", "damo/speech_fsmn", "v2.0.2"
    )
    assert not (
        tmp_path / "models/index-tts/hf-home/hub/models--damo--speech_fsmn/refs/main"
    ).exists()


def test_hf_snapshot_cache_forwards_allow_patterns(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    captured: dict[str, object] = {}

    def snapshot_download(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(installer, "_hf_module", lambda: (None, snapshot_download))
    monkeypatch.setattr(installer, "_hf_repo_total_bytes", lambda resource: None)

    installer._download_hf_snapshot_cache(
        {
            "kind": "hf_snapshot_cache",
            "repo_id": "amphion/MaskGCT",
            "cache_dir": "models/index-tts/hf-home/hub",
            "allow_patterns": ["semantic_codec/*"],
        },
        lambda event: None,
    )

    assert captured["repo_id"] == "amphion/MaskGCT"
    assert captured["allow_patterns"] == ["semantic_codec/*"]
    assert str(captured["cache_dir"]).endswith("models\\index-tts\\hf-home\\hub") or str(
        captured["cache_dir"]
    ).endswith("models/index-tts/hf-home/hub")


def test_campplus_install_plan_provisions_environment_and_pipeline_packages():
    plan = MODEL_INSTALL_PLANS["campplus_speaker_diarization"]
    assert plan["environment"]["venv_dir"] == "services/speaker-diarization-service/.venv"
    assert plan["installation_marker"].endswith(
        "runtime/model-install-state/campplus_speaker_diarization.json"
    )

    resources = plan["resources"]
    assert {resource["model_id"] for resource in resources} == {
        "iic/speech_campplus_speaker-diarization_common",
        "damo/speech_campplus_sv_zh-cn_16k-common",
        "damo/speech_campplus-transformer_scl_zh-cn_16k-common",
        "damo/speech_fsmn_vad_zh-cn-16k-common-pytorch",
    }
    assert {resource["cache_dir"] for resource in resources} == {
        "models/speaker-diarization/modelscope-cache"
    }
    commands = " ".join(" ".join(command) for command in plan["environment"]["setup_commands"])
    assert "services/speaker-diarization-service" in commands


def test_tiger_install_plan_provisions_environment_and_inference_dependencies():
    plan = MODEL_INSTALL_PLANS["tiger-dnr"]
    assert plan["environment"]["venv_dir"] == "services/tiger-dnr-service/.venv"
    assert plan["installation_marker"].endswith("runtime/model-install-state/tiger-dnr.json")
    commands = " ".join(" ".join(command) for command in plan["environment"]["setup_commands"])
    assert "services/tiger-dnr-service" in commands
    assert "pytorch-lightning" in commands
    # 官方 requirements 里的 triton 在 Windows 装不上，推理依赖必须显式列出
    assert "triton" not in commands
    assert "safetensors" in commands

    # ffmpeg 必须随目录自带，否则拷到没有系统 ffmpeg 的机器无法解码
    ffmpeg_resources = [
        resource for resource in plan["resources"] if resource["kind"] == "ffmpeg_shared_zip"
    ]
    assert len(ffmpeg_resources) == 1
    assert ffmpeg_resources[0]["target"] == "services/tiger-dnr-service/.venv/ffmpeg"


def test_modelscope_cache_download_uses_returned_snapshot_directory(tmp_path, monkeypatch):
    import sys
    import types

    from app.services.model_installer import ModelInstallError

    snapshot_dir = (
        tmp_path
        / "models/speaker-diarization/modelscope-cache/models"
        / "iic--speech_campplus_speaker-diarization_common"
        / "snapshots"
        / "master"
    )
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "config.yaml").write_text("model: CAMPPlus", encoding="utf-8")

    recorded = {}

    def snapshot_download(model_id, **kwargs):
        recorded["model_id"] = model_id
        recorded["kwargs"] = kwargs
        return str(snapshot_dir)

    monkeypatch.setitem(
        sys.modules, "modelscope", types.SimpleNamespace(snapshot_download=snapshot_download)
    )

    installer = ModelInstaller(tmp_path)
    # 新逻辑会尝试查询 ModelScope 仓库总字节；单元测试不允许真实网络请求
    monkeypatch.setattr(installer, "_modelscope_repo_total_bytes", lambda resource: None)
    installer._download_modelscope_cache(
        {
            "kind": "modelscope_cache",
            "model_id": "iic/speech_campplus_speaker-diarization_common",
            "revision": "master",
            "cache_dir": "models/speaker-diarization/modelscope-cache",
        },
        lambda event: None,
    )

    assert recorded["model_id"] == "iic/speech_campplus_speaker-diarization_common"
    assert recorded["kwargs"]["revision"] == "master"
    assert recorded["kwargs"]["cache_dir"].endswith("models\\speaker-diarization\\modelscope-cache") or (
        recorded["kwargs"]["cache_dir"].endswith("models/speaker-diarization/modelscope-cache")
    )

    empty_dir = tmp_path / "empty-snapshot"
    empty_dir.mkdir()
    monkeypatch.setitem(
        sys.modules,
        "modelscope",
        types.SimpleNamespace(snapshot_download=lambda model_id, **kwargs: str(empty_dir)),
    )
    with pytest.raises(ModelInstallError):
        installer._download_modelscope_cache(
            {
                "kind": "modelscope_cache",
                "model_id": "iic/speech_campplus_speaker-diarization_common",
                "revision": "master",
                "cache_dir": "models/speaker-diarization/modelscope-cache",
            },
            lambda event: None,
        )


def test_url_zip_extract_redownloads_corrupt_cache(tmp_path, monkeypatch):
    import io
    import zipfile as zipfile_module

    from app.services.model_installer import ModelInstaller

    installer = ModelInstaller(tmp_path)
    cache = tmp_path / "runtime/model-download-cache/nltk_data.zip"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"PK\x03\x04truncated")

    payload = io.BytesIO()
    with zipfile_module.ZipFile(payload, "w") as archive:
        archive.writestr("nltk_data/corpora/cmudict.zip", b"dict")
    data = payload.getvalue()

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size: int = -1) -> bytes:
            chunk = self._body[:size] if size and size > 0 else self._body
            self._body = self._body[len(chunk):]
            return chunk

    monkeypatch.setattr("urllib.request.urlopen", lambda url, timeout=120: FakeResponse(data))

    installer._download_url_zip_extract(
        {
            "url": "https://example.invalid/nltk_data.zip",
            "cache_path": "runtime/model-download-cache/nltk_data.zip",
            "target": "services/gptsovits-service/.venv",
            "marker": "nltk_data/corpora/cmudict.zip",
        },
        lambda event: None,
    )

    marker = tmp_path / "services/gptsovits-service/.venv/nltk_data/corpora/cmudict.zip"
    assert marker.is_file()


def test_gptsovits_install_plan_preinstalls_opencc_and_service():
    plan = MODEL_INSTALL_PLANS["gpt_sovits_v2pro"]
    commands = plan["environment"]["setup_commands"]
    joined = " ".join(" ".join(command) for command in commands)
    # 预装 opencc wheel，避免官方 requirements 的 --no-binary=opencc 在 Windows 上编译源码
    assert any(command[:5] == ["{python}", "-m", "pip", "install", "opencc"] for command in commands)
    assert "services/gptsovits-service" in joined
    assert plan["installation_marker"].endswith("gpt_sovits_v2pro.json")


def test_service_kit_declares_python_multipart():
    # service-kit 的 /v1/clone 使用 Form/File，缺少 python-multipart 会导致服务无法启动
    text = (REPO_ROOT / "bobogen-service-kit" / "pyproject.toml").read_text(encoding="utf-8")
    assert "python-multipart" in text


def test_service_packages_declare_explicit_discovery():
    service_pyprojects = sorted((REPO_ROOT / "services").glob("*/pyproject.toml"))
    assert service_pyprojects
    for pyproject in service_pyprojects:
        text = pyproject.read_text(encoding="utf-8")
        assert "[tool.setuptools.packages.find]" in text, pyproject


def test_cosyvoice_install_plan_provisions_service_environment():
    plan = MODEL_INSTALL_PLANS["cosyvoice2"]
    assert plan["environment"]["venv_dir"] == "services/cosyvoice-service/.venv"
    commands = plan["environment"]["setup_commands"]
    joined = " ".join(" ".join(command) for command in commands)
    # 依赖清单改为过滤副本：torch/torchaudio 由安装器单独安装，pip 不再按
    # 上游固定的 cu121 版本先下载一遍
    assert "runtime/model-install-state/cosyvoice2-requirements.txt" in joined
    assert "models/cosyvoice/repo/requirements.txt" not in joined
    assert "services/cosyvoice-service" in joined
    # CosyVoice upstream pins the older cu121 wheels; the portable Windows
    # runtime installs the matching cu128 pair exactly once.
    assert any(
        "torch==2.11.0+cu128" in " ".join(command)
        and "torchaudio==2.11.0+cu128" in " ".join(command)
        and "download.pytorch.org/whl/cu128" in " ".join(command)
        for command in commands
    )
    assert not any("--force-reinstall" in command for command in commands)
    # openai-whisper 需在隔离环境外构建并跳过依赖，避免缺 pkg_resources
    assert any(
        "openai-whisper==20231117" in command and "--no-build-isolation" in command
        for command in commands
    )
    # torchaudio 2.11 uses TorchCodec for audio loading; pin the bridge to the
    # same version already verified with the repository-wide cu128 runtime.
    assert any(
        command[:5] == ["{python}", "-m", "pip", "install", "torchcodec==0.16.0"]
        for command in commands
    )
    ffmpeg_resources = [
        resource for resource in plan["resources"] if resource["kind"] == "ffmpeg_shared_zip"
    ]
    assert len(ffmpeg_resources) == 1
    assert ffmpeg_resources[0]["target"] == "services/cosyvoice-service/.venv/ffmpeg"
    assert plan["installation_marker"].endswith("cosyvoice2.json")


def test_cosyvoice_install_plan_installs_torch_only_once():
    commands = MODEL_INSTALL_PLANS["cosyvoice2"]["environment"]["setup_commands"]

    torch_commands = [
        command
        for command in commands
        if any(arg.startswith(("torch==", "torchaudio==")) for arg in command)
    ]
    # cu128 torch/torchaudio 只在 requirements 之前安装一次，不再先装 cu121 再强装
    assert len(torch_commands) == 1
    torch_command = torch_commands[0]
    assert "torch==2.11.0+cu128" in torch_command
    assert "torchaudio==2.11.0+cu128" in torch_command
    assert "https://download.pytorch.org/whl/cu128" in torch_command
    assert not any("--force-reinstall" in command for command in commands)

    requirements_commands = [command for command in commands if "-r" in command]
    assert len(requirements_commands) == 1
    assert requirements_commands[0][-1] == (
        "runtime/model-install-state/cosyvoice2-requirements.txt"
    )
    assert commands.index(torch_commands[0]) < commands.index(requirements_commands[0])


def test_cosyvoice_requirements_copy_skips_torch_but_keeps_other_dependencies(
    tmp_path, monkeypatch
):
    installer = ModelInstaller(tmp_path)
    source = tmp_path / "models/cosyvoice/repo/requirements.txt"
    source.parent.mkdir(parents=True)
    source.write_text(
        "--extra-index-url https://download.pytorch.org/whl/cu121\n"
        "numpy==1.26.4\n"
        "torch==2.3.1\n"
        "torchaudio==2.3.1\n"
        "openai-whisper==20231117\n",
        encoding="utf-8",
    )
    executed: list[list[str]] = []
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append(args),
    )

    installer._install_dependencies(
        MODEL_INSTALL_PLANS["cosyvoice2"]["environment"],
        tmp_path / "services/cosyvoice-service/.venv/Scripts/python.exe",
        lambda event: None,
    )

    filtered = (
        tmp_path / "runtime/model-install-state/cosyvoice2-requirements.txt"
    ).read_text(encoding="utf-8")
    assert "torch==2.3.1" not in filtered
    assert "torchaudio" not in filtered
    # 其余固定依赖必须完整保留，否则 CosyVoice 运行期会缺包
    assert "numpy==1.26.4" in filtered
    assert "openai-whisper==20231117" in filtered
    assert any(
        command[-1] == "runtime/model-install-state/cosyvoice2-requirements.txt"
        for command in executed
    )


def test_installer_retries_dependencies_when_environment_is_incomplete(tmp_path, monkeypatch):
    from app.services.model_installer import ModelInstaller

    installer = ModelInstaller(tmp_path)
    venv_python = tmp_path / "services/cosyvoice-service/.venv/Scripts/python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"python")
    requirements = tmp_path / "models/cosyvoice/repo/requirements.txt"
    requirements.parent.mkdir(parents=True)
    requirements.write_text("torch==2.3.1\ntorchaudio==2.3.1\nnumpy==1.26.4\n", encoding="utf-8")
    executed: list[list[str]] = []

    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(installer, "_ensure_environment", lambda env, progress: venv_python)

    def fake_run_command(args, cwd, progress, env=None):
        executed.append(args)
        _provision_venv_core_packages(tmp_path / "services/cosyvoice-service/.venv")

    monkeypatch.setattr(installer, "_run_command", fake_run_command)
    monkeypatch.setattr(installer, "_download_resource", lambda resource, progress: None)

    installer.run({"id": "cosyvoice2", "required_paths": []}, "repair", lambda event: None)

    assert executed, "缺少完成记录时应重新执行依赖安装"
    assert (tmp_path / "runtime/model-install-state/cosyvoice2.json").is_file()


def test_repair_reruns_setup_even_when_receipt_exists(tmp_path, monkeypatch):
    from app.services.model_installer import ModelInstaller

    installer = ModelInstaller(tmp_path)
    venv_python = tmp_path / "services/cosyvoice-service/.venv/Scripts/python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"python")
    requirements = tmp_path / "models/cosyvoice/repo/requirements.txt"
    requirements.parent.mkdir(parents=True)
    requirements.write_text("torch==2.3.1\ntorchaudio==2.3.1\nnumpy==1.26.4\n", encoding="utf-8")
    marker = tmp_path / "runtime/model-install-state/cosyvoice2.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    executed: list[list[str]] = []

    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(installer, "_ensure_environment", lambda env, progress: venv_python)

    def fake_run_command(args, cwd, progress, env=None):
        executed.append(args)
        _provision_venv_core_packages(tmp_path / "services/cosyvoice-service/.venv")

    monkeypatch.setattr(installer, "_run_command", fake_run_command)
    monkeypatch.setattr(installer, "_download_resource", lambda resource, progress: None)

    installer.run({"id": "cosyvoice2", "required_paths": []}, "repair", lambda event: None)

    assert executed, "修复操作应强制重跑安装步骤，以补齐缺失的依赖"


def test_installer_early_returns_when_marker_already_present(tmp_path, monkeypatch):
    from app.services.model_installer import ModelInstaller

    installer = ModelInstaller(tmp_path)
    _create_ready_venv(tmp_path / "services/cosyvoice-service/.venv")
    marker = tmp_path / "runtime/model-install-state/cosyvoice2.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    executed: list[list[str]] = []

    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append(args),
    )

    installer.run({"id": "cosyvoice2", "required_paths": []}, "download", lambda event: None)

    assert executed == [], "安装记录存在且资源就绪时应直接早退"


def test_gptsovits_install_plan_provisions_ffmpeg_inside_its_virtual_environment():
    plan = MODEL_INSTALL_PLANS["gpt_sovits_v2pro"]
    resource = next(resource for resource in plan["resources"] if resource["kind"] == "ffmpeg_shared_zip")

    assert resource["target"] == "services/gptsovits-service/.venv/ffmpeg"
    # BtbN/FFmpeg-Builds 已迁移为 FFmpeg-Builds/FFmpeg-Builds；原来的 GitHub
    # API asset 链接会返回 404，这里固定到 monthly autobuild 的发布页下载地址。
    assert resource["url"] == (
        "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/"
        "autobuild-2026-10-31-12-59/"
        "ffmpeg-n8.1.3-27-g8dca1586f4-win64-lgpl-shared-8.1.zip"
    )
    assert resource["sha256"] == "5cef7bc48e513f3cee7c881e8b2999d835541edb1846c3e89443a67f8f8556ab"
    assert resource["package_glob"] == "ffmpeg-*-win64-lgpl-shared-*"
    assert resource["cache_path"].endswith("ffmpeg-n8.1-win64-lgpl-shared-20261031.zip")



def test_install_request_operates_only_on_selected_model(tmp_path, monkeypatch):
    recorded_steps = []
    executed_commands = []

    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(
        installer,
        "_ensure_source",
        lambda source, progress: recorded_steps.append(("source", source["url"])),
    )
    monkeypatch.setattr(
        installer,
        "_ensure_environment",
        lambda env_config, progress: tmp_path / "fake-python.exe",
    )
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed_commands.append((args, env)),
    )
    # qwen3 现在带一条 hf_snapshot_cache 权重资源；单测不允许真下载
    monkeypatch.setattr(
        installer,
        "_download_hf_snapshot_cache",
        lambda resource, progress: recorded_steps.append(("weights", resource["repo_id"])),
    )

    fake_model = {
        "id": "qwen3_asr_0_6b",
        "required_paths": [],
    }

    events = []
    installer.run(fake_model, "download", lambda event: events.append(event))

    assert any(ev.step == "source" and ev.message == "下载官方仓库" for ev in events)
    assert any(ev.step == "environment" and ev.message == "准备 Python 环境" for ev in events)
    assert any(ev.step == "dependencies" and ev.message == "安装官方依赖" for ev in events)
    assert any(ev.step == "done" and ev.message == "安装完成" for ev in events)
    assert len(recorded_steps) == 2
    assert recorded_steps[0] == ("source", "https://github.com/QwenLM/Qwen3-ASR.git")
    # 只处理所选模型的清单：qwen3 的权重资源来自它自己的计划
    assert recorded_steps[1] == ("weights", "Qwen/Qwen3-ASR-0.6B")
    marker = tmp_path / "runtime/model-install-state/qwen3_asr_0_6b.json"
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8").find('"model_id": "qwen3_asr_0_6b"') >= 0


def test_mirror_setting_is_process_scoped_and_does_not_mutate_persistent_environment(
    tmp_path, monkeypatch
):
    original_hf_endpoint = os.environ.get("HF_ENDPOINT")
    passed_env = {}

    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(
        installer,
        "_ensure_environment",
        lambda env_config, progress: tmp_path / "fake-python.exe",
    )

    def fake_run_command(args, cwd, progress, env=None):
        if env:
            passed_env.update(env)

    monkeypatch.setattr(installer, "_run_command", fake_run_command)

    # 开启镜像时 qwen3 会先尝试 ModelScope；这里让 MS 立即失败以便同时
    # 覆盖“回退 HF”分支，HF 下载本身用空实现避免真实网络。
    def fail_modelscope(request, timeout=60.0):
        raise OSError("modelscope 不可用（测试）")

    monkeypatch.setattr(installer, "_modelscope_open", fail_modelscope)
    monkeypatch.setattr(installer, "_download_hf_snapshot_cache", lambda resource, progress: None)

    fake_model = {
        "id": "qwen3_asr_0_6b",
        "required_paths": [],
    }

    installer.run(
        fake_model,
        "download",
        lambda event: None,
        mirror="https://custom-mirror.example.com",
    )

    assert passed_env.get("HF_ENDPOINT") == "https://custom-mirror.example.com"
    assert os.environ.get("HF_ENDPOINT") == original_hf_endpoint


def test_install_dependencies_injects_pip_index_url(tmp_path, monkeypatch):
    from app.services.model_source import ModelSourceConfig

    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    monkeypatch.setattr("app.services.model_installer.probe_indexes", lambda _: [])
    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping(
        {"modelscope_enabled": True, "pip_mirror_enabled": True}
    )

    executed = []
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append((args, env)),
    )

    env_config = {
        "venv_dir": "services/pip-mirror-test/.venv",
        "setup_commands": [["{python}", "-m", "pip", "install", "numpy"]],
    }
    python_exe = tmp_path / "services/pip-mirror-test/.venv/Scripts/python.exe"
    installer._install_dependencies(env_config, python_exe, lambda event: None)

    assert len(executed) == 1
    args, env = executed[0]
    assert env["PIP_INDEX_URL"] == "https://mirrors.aliyun.com/pypi/simple/"
    assert env["HF_ENDPOINT"] == "https://hf-mirror.com"
    # 只注入环境变量，不往 setup_commands 里追加 --index-url
    assert args == [str(python_exe), "-m", "pip", "install", "numpy"]
    assert not any("--index-url" in arg for arg in args)


def test_pip_install_retries_ranked_sources_without_rerouting_explicit_indexes(tmp_path, monkeypatch):
    from app.services.model_source import ModelSourceConfig, pip_index_presets

    first, second = [preset["url"] for preset in pip_index_presets()[:2]]
    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping(
        {"pip_mirror_enabled": True, "pip_index_url": first}
    )
    monkeypatch.setattr(installer, "_ordered_pip_indexes", lambda *_: [first, second])
    executed = []

    def run(args, cwd, progress, env=None):
        executed.append((args, env.get("PIP_INDEX_URL")))
        if env.get("PIP_INDEX_URL") == first:
            raise ModelInstallError("mirror fetch failed")

    monkeypatch.setattr(installer, "_run_command", run)
    command = ["python", "-m", "pip", "install", "numpy"]
    installer._run_pip_command(command, {}, lambda _: None)
    assert executed == [(command, first), (command, second)]

    executed.clear()
    pinned = [*command, "--index-url=https://download.pytorch.org/whl/cu128"]
    installer._run_pip_command(pinned, {}, lambda _: None)
    assert executed == [(pinned, None)]


def test_install_dependencies_keeps_pip_mirror_with_legacy_mirror_argument(tmp_path, monkeypatch):
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    installer = ModelInstaller(tmp_path)
    installer._source_config = installer._resolve_source_config(
        "https://custom-mirror.example.com", None
    )

    executed = []
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append(env),
    )

    installer._install_dependencies(
        {
            "venv_dir": "services/pip-mirror-test/.venv",
            "setup_commands": [["{python}", "-m", "pip", "--version"]],
        },
        tmp_path / "python.exe",
        lambda event: None,
    )

    assert executed[0]["HF_ENDPOINT"] == "https://custom-mirror.example.com"
    assert executed[0]["PIP_INDEX_URL"] == "https://mirrors.aliyun.com/pypi/simple/"


def test_install_dependencies_keeps_pip_mirror_when_modelscope_is_off(tmp_path, monkeypatch):
    """只关模型镜像时 pip 镜像仍然生效（两个开关互不影响）。"""

    from app.services.model_source import ModelSourceConfig

    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping(
        {"modelscope_enabled": False, "pip_mirror_enabled": True}
    )

    executed = []
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append(env),
    )
    installer._install_dependencies(
        {
            "venv_dir": "services/pip-mirror-test/.venv",
            "setup_commands": [["{python}", "-m", "pip", "--version"]],
        },
        tmp_path / "python.exe",
        lambda event: None,
    )

    assert executed[0]["PIP_INDEX_URL"] == "https://mirrors.aliyun.com/pypi/simple/"
    assert "HF_ENDPOINT" not in executed[0]
    assert "MODELSCOPE_DOMAIN" not in executed[0]


def test_install_dependencies_keeps_modelscope_when_pip_mirror_is_off(tmp_path, monkeypatch):
    """只关 pip 镜像时模型镜像仍然生效，且不注入 PIP_INDEX_URL。"""

    from app.services.model_source import ModelSourceConfig

    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping(
        {"modelscope_enabled": True, "pip_mirror_enabled": False}
    )

    executed = []
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append(env),
    )
    installer._install_dependencies(
        {
            "venv_dir": "services/pip-mirror-test/.venv",
            "setup_commands": [["{python}", "-m", "pip", "--version"]],
        },
        tmp_path / "python.exe",
        lambda event: None,
    )

    assert executed[0]["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert executed[0]["MODELSCOPE_DOMAIN"] == "www.modelscope.cn"
    assert "PIP_INDEX_URL" not in executed[0]


def test_modelscope_channel_follows_modelscope_switch(tmp_path):
    """modelscope_enabled=false 时权重通道禁用，映射返回 None。"""

    from app.services.model_source import ModelSourceConfig

    installer = ModelInstaller(tmp_path)
    resource = {"modelscope": {"repo_id": "iic/SenseVoiceSmall", "revision": "master"}}

    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": False})
    assert installer._modelscope_mapping(resource) is None

    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": True})
    mapping = installer._modelscope_mapping(resource)
    assert mapping is not None
    assert mapping["repo_id"] == "iic/SenseVoiceSmall"
    assert installer._modelscope_base_url() == "https://www.modelscope.cn"


def test_install_dependencies_omits_pip_index_url_when_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    installer = ModelInstaller(tmp_path)

    executed = []
    monkeypatch.setattr(
        installer,
        "_run_command",
        lambda args, cwd, progress, env=None: executed.append(env),
    )

    installer._install_dependencies(
        {
            "venv_dir": "services/pip-mirror-test/.venv",
            "setup_commands": [["{python}", "-m", "pip", "--version"]],
        },
        tmp_path / "python.exe",
        lambda event: None,
    )

    assert executed
    assert "PIP_INDEX_URL" not in executed[0]


def test_status_distinguishes_repository_readiness_from_runtime_weight_readiness(tmp_path):
    qwen_model = next(m for m in MODEL_CATALOG if m["id"] == "qwen3_asr_0_6b")

    detected_stopped = _detect_model(qwen_model, process_manager=None)
    assert detected_stopped["runtime_weight_policy"] == "upstream_managed"
    assert detected_stopped["runtime_state"] == "stopped"

    mock_manager = MagicMock()
    mock_process_loading = SimpleNamespace(
        is_running=True,
        health_status={"ready": False},
    )
    mock_manager.get_process.return_value = mock_process_loading
    detected_loading = _detect_model(qwen_model, process_manager=mock_manager)
    assert detected_loading["runtime_state"] == "loading_weights"
    assert "正在下载/加载权重" in detected_loading["runtime_message"]

    mock_process_ready = SimpleNamespace(
        is_running=True,
        health_status={"ready": True},
    )
    mock_manager.get_process.return_value = mock_process_ready
    detected_ready = _detect_model(qwen_model, process_manager=mock_manager)
    assert detected_ready["runtime_state"] == "ready"
    assert "权重已就绪" in detected_ready["runtime_message"]


def test_complete_repair_reuses_local_resources_without_downloading_again(tmp_path, monkeypatch):
    required_path = "models/tiger/TIGER-DnR/local.marker"
    target = tmp_path / required_path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"already downloaded")

    marker_path = tmp_path / "runtime/model-install-state/tiger-dnr.json"
    marker_path.parent.mkdir(parents=True)
    marker_path.write_text("{}", encoding="utf-8")

    _create_ready_venv(tmp_path / "services/tiger-dnr-service/.venv")

    installer = ModelInstaller(tmp_path)
    calls = []
    dependency_runs = []
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(installer, "_download_resource", lambda resource, progress: calls.append(resource))
    monkeypatch.setattr(
        installer,
        "_install_dependencies",
        lambda env_config, python_exe, progress, mirror=None: dependency_runs.append(mirror),
    )

    events = []
    installer.run(
        {"id": "tiger-dnr", "required_paths": [required_path]},
        "repair",
        events.append,
        mirror="https://new-mirror.example.com",
    )

    # 资源已完整：修复只重跑环境依赖（用于补齐运行期依赖），绝不再下载资源
    assert calls == []
    assert dependency_runs == ["https://new-mirror.example.com"]
    assert any(event.step == "done" for event in events)


@pytest.mark.parametrize("operation", ["download", "repair"])
def test_missing_core_dependencies_is_not_short_circuited(tmp_path, monkeypatch, operation):
    """权重完整 + 旧 marker 存在但 .venv 缺核心包时，必须补装依赖而不是早退。"""

    venv_dir = tmp_path / "services/qwen3-tts-service/.venv"
    venv_python = venv_dir / "Scripts/python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"python")
    (venv_dir / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    site_packages = venv_dir / "Lib/site-packages"
    (site_packages / "pip").mkdir(parents=True)
    (site_packages / "setuptools").mkdir()

    checkpoints = tmp_path / "models/qwen3-tts/checkpoints"
    checkpoints.mkdir(parents=True)
    (checkpoints / "config.json").write_text("{}", encoding="utf-8")
    (checkpoints / "model.safetensors").write_bytes(b"weights")
    marker = tmp_path / "runtime/model-install-state/qwen3_tts.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"installed_at": "old"}', encoding="utf-8")

    installer = ModelInstaller(tmp_path)
    executed: list[list[str]] = []
    downloads: list[dict] = []

    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(
        installer,
        "_download_resource_with_isolation",
        lambda resource, progress: downloads.append(resource),
    )

    def fake_run_command(args, cwd, progress, env=None):
        executed.append(args)
        if "install" in args:
            _provision_venv_core_packages(venv_dir)

    monkeypatch.setattr(installer, "_run_command", fake_run_command)

    events: list[InstallProgress] = []
    installer.run(
        {
            "id": "qwen3_tts",
            "required_paths": ["models/qwen3-tts/checkpoints"],
        },
        operation,
        events.append,
    )

    joined = [" ".join(command) for command in executed]
    assert any(
        "install" in command and "-e" in command and "qwen3-tts-service" in command
        for command in joined
    )
    assert downloads == [], "已有权重完整时不应重复下载资源"
    assert not any("资源已经完整，无需重复下载" in event.message for event in events)
    assert '"installed_at": "old"' not in marker.read_text(encoding="utf-8")


def test_missing_core_dependencies_failure_does_not_rewrite_marker(tmp_path, monkeypatch):
    venv_dir = tmp_path / "services/qwen3-tts-service/.venv"
    venv_python = venv_dir / "Scripts/python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"python")
    (venv_dir / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    (venv_dir / "Lib/site-packages/setuptools").mkdir(parents=True)

    checkpoints = tmp_path / "models/qwen3-tts/checkpoints"
    checkpoints.mkdir(parents=True)
    (checkpoints / "model.safetensors").write_bytes(b"weights")
    marker = tmp_path / "runtime/model-install-state/qwen3_tts.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"installed_at": "old"}', encoding="utf-8")

    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(installer, "_run_command", lambda *args, **kwargs: None)

    with pytest.raises(ModelInstallError, match="仍缺少核心运行依赖"):
        installer.run(
            {
                "id": "qwen3_tts",
                "required_paths": ["models/qwen3-tts/checkpoints"],
            },
            "repair",
            lambda event: None,
        )

    assert '"installed_at": "old"' in marker.read_text(encoding="utf-8")


def test_gated_stable_audio_download_passes_stored_token_to_huggingface(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    captured_kwargs = {}
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(
        installer, "_ensure_environment", lambda env_config, progress: tmp_path / "python.exe"
    )
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)

    def snapshot_download(**kwargs):
        captured_kwargs.update(kwargs)
        snapshot = (
            Path(kwargs["cache_dir"])
            / "models--stabilityai--stable-audio-3-small-sfx"
            / "snapshots"
            / "revision"
        )
        snapshot.mkdir(parents=True)
        (snapshot / "config.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        installer,
        "_hf_module",
        lambda: (None, snapshot_download),
    )

    installer.run(
        {
            "id": "stable_audio_3_small_sfx",
            "required_paths": [
                "models/stable-audio-3/hf-home/hub/models--stabilityai--stable-audio-3-small-sfx/snapshots"
            ],
        },
        "download",
        lambda event: None,
        hf_token="hf_example_secret_1234",
    )

    assert captured_kwargs["repo_id"] == "stabilityai/stable-audio-3-small-sfx"
    assert captured_kwargs["token"] == "hf_example_secret_1234"


def _run_manager_job_with_loop(tmp_path, catalog, prefetch):
    import asyncio
    import threading
    import time

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    manager = ModelInstallManager(tmp_path, catalog, prefetch=prefetch)
    manager._installer.run = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        job = manager.start(catalog[0]["id"], "download", main_loop=loop)
        deadline = time.monotonic() + 5
        final = job
        while time.monotonic() < deadline:
            final = manager.get(job["id"])
            if final["state"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
    finally:
        loop.call_soon_threadsafe(loop.stop)
    return final


def test_upstream_managed_install_job_prefetches_official_weights(tmp_path):
    prefetched: list[str] = []

    async def prefetch(model_id: str) -> None:
        prefetched.append(model_id)

    final = _run_manager_job_with_loop(
        tmp_path,
        [
            {
                "id": "qwen_test",
                "required_paths": ["models/qwen-test/repo"],
                "runtime_weight_policy": "upstream_managed",
            }
        ],
        prefetch,
    )

    assert final["state"] == "succeeded"
    assert prefetched == ["qwen_test"]
    assert any("正在预取官方权重" in line for line in final["logs"])
    weights_marker = tmp_path / "runtime/model-install-state/qwen_test.weights.json"
    assert weights_marker.is_file()
    assert '"weights_prefetched": true' in weights_marker.read_text(encoding="utf-8")


def test_platform_managed_install_job_does_not_prefetch_weights(tmp_path):
    prefetched: list[str] = []

    async def prefetch(model_id: str) -> None:
        prefetched.append(model_id)

    final = _run_manager_job_with_loop(
        tmp_path,
        [
            {
                "id": "platform_test",
                "required_paths": ["models/platform-test/repo"],
                "runtime_weight_policy": "platform_managed",
            }
        ],
        prefetch,
    )

    assert final["state"] == "succeeded"
    assert prefetched == []


def test_upstream_managed_prefetch_reports_written_bytes(tmp_path):
    import asyncio
    import threading

    observed: list[str] = []
    progress_seen: list[dict] = []

    async def prefetch(model_id: str) -> None:
        target = tmp_path / "models/qwen-test/weights.bin"
        target.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(5):
            with target.open("ab") as handle:
                handle.write(b"x" * (1024 * 1024))
            await asyncio.sleep(0.8)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    manager = ModelInstallManager(
        tmp_path,
        [
            {
                "id": "qwen_test",
                "required_paths": ["models/qwen-test/repo"],
                "runtime_weight_policy": "upstream_managed",
                "runtime": {"cwd": "models/qwen-test/repo"},
            }
        ],
        prefetch=prefetch,
    )
    manager._installer.run = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        job = manager.start("qwen_test", "download", main_loop=loop)
        deadline = time.monotonic() + 30
        final = job
        while time.monotonic() < deadline:
            final = manager.get(job["id"])
            message = final.get("message") or ""
            if message and message not in observed:
                observed.append(message)
            job_progress = final.get("progress") or {}
            if job_progress.get("transferred_bytes"):
                progress_seen.append(dict(job_progress))
            if final["state"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
    finally:
        loop.call_soon_threadsafe(loop.stop)

    assert final["state"] == "succeeded"
    assert any("已写入" in message for message in observed), observed
    assert any("官方权重预取完成" in line for line in final["logs"]), final["logs"]
    assert progress_seen, final["progress"]
    assert all(item["total_bytes"] is None for item in progress_seen), progress_seen
    assert final["progress"] == {
        "fraction": 1.0,
        "message": "模型资源已准备完成",
        "transferred_bytes": None,
        "total_bytes": None,
        "bytes_per_second": None,
        "eta_seconds": None,
    }


def test_all_ffmpeg_shared_zip_resources_use_fixed_release_url():
    for plan in MODEL_INSTALL_PLANS.values():
        for resource in plan.get("resources", []):
            if resource["kind"] != "ffmpeg_shared_zip":
                continue
            # GitHub API 的 asset 链接会随 release 清理而失效，必须固定到发布页 URL
            assert "api.github.com" not in resource["url"]
            assert "/releases/download/" in resource["url"]


def test_ensure_source_uses_shallow_clone_then_pins_revision(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    revision = "a" * 40
    commands: list[list[str]] = []

    def fake_run_git_command(args, progress, *, label=None, timeout=None, parse_progress=False):
        commands.append(list(args))
        if args[0] == "git" and args[1] == "clone":
            staging = Path(args[-1])
            staging.mkdir(parents=True)
            (staging / ".git").mkdir()

    monkeypatch.setattr(installer, "_run_git_command", fake_run_git_command)

    installer._ensure_source(
        {
            "url": "https://github.com/example/demo.git",
            "target": "models/demo/repo",
            "revision": revision,
        },
        lambda event: None,
    )

    clone = commands[0]
    assert clone[:6] == ["git", "clone", "--depth", "1", "--no-tags", "--single-branch"]
    assert "--progress" in clone
    assert clone[-1] != str(tmp_path / "models/demo/repo"), "克隆应先落到 staging 目录"

    staging = Path(clone[-1])
    fetch = commands[1]
    assert fetch[:3] == ["git", "-C", str(staging)]
    assert fetch[3:6] == ["fetch", "--depth", "1"]
    assert fetch[-1] == revision
    checkout = commands[2]
    assert checkout[:3] == ["git", "-C", str(staging)]
    assert checkout[3:5] == ["checkout", "--detach"]
    assert checkout[-1] == revision

    # staging 原子替换为最终目录，且安装结束不留临时目录
    assert (tmp_path / "models/demo/repo/.git").is_dir()
    assert not (tmp_path / "models/demo/repo").is_symlink()
    leftovers = [
        path
        for path in (tmp_path / "models/demo").iterdir()
        if path.name != "repo"
    ]
    assert leftovers == []


def test_ensure_source_falls_back_to_full_clone_when_shallow_checkout_fails(
    tmp_path, monkeypatch
):
    installer = ModelInstaller(tmp_path)
    revision = "b" * 40
    clones: list[list[str]] = []
    checkouts = 0
    messages: list[str] = []

    def fake_run_git_command(args, progress, *, label=None, timeout=None, parse_progress=False):
        nonlocal checkouts
        if args[0] == "git" and args[1] == "clone":
            clones.append(list(args))
            staging = Path(args[-1])
            staging.mkdir(parents=True)
            (staging / ".git").mkdir()
            return
        if "checkout" in args:
            checkouts += 1
            if checkouts == 1:
                raise ModelInstallError("浅克隆不包含目标提交")

    monkeypatch.setattr(installer, "_run_git_command", fake_run_git_command)

    installer._ensure_source(
        {
            "url": "https://github.com/example/demo.git",
            "target": "models/demo/repo",
            "revision": revision,
        },
        lambda event: messages.append(event.message),
    )

    assert len(clones) == 2
    assert "--depth" in clones[0]
    assert "--depth" not in clones[1]
    assert "--progress" in clones[1]

def test_upstream_managed_prefetch_stall_reports_timeout(tmp_path, monkeypatch):
    """R-46：provider 连上了但完全不下载时，任务必须判失败而不是无限挂起。"""

    import asyncio
    import threading

    from app.services import model_installer as installer_module

    monkeypatch.setattr(installer_module, "PREFETCH_STALL_TIMEOUT_SECONDS", 0.5)

    async def prefetch(model_id: str) -> None:
        while True:
            await asyncio.sleep(0.2)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    manager = ModelInstallManager(
        tmp_path,
        [
            {
                "id": "qwen_test",
                "required_paths": ["models/qwen-test/repo"],
                "runtime_weight_policy": "upstream_managed",
            }
        ],
        prefetch=prefetch,
    )
    manager._installer.run = lambda *args, **kwargs: None  # type: ignore[assignment]
    try:
        job = manager.start("qwen_test", "download", main_loop=loop)
        deadline = time.monotonic() + 20
        final = job
        while time.monotonic() < deadline:
            final = manager.get(job["id"])
            if final["state"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
    finally:
        loop.call_soon_threadsafe(loop.stop)
    assert final["state"] == "failed"
    assert "停滞" in final["message"]
    assert "续传" in final["message"]


def test_run_job_reports_fallback_message_when_exception_is_blank(tmp_path):
    """R-46：httpx.ReadTimeout 的 str() 是空串，失败任务不能因此没有原因。"""

    import asyncio
    import threading

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    manager = ModelInstallManager(
        tmp_path,
        [
            {
                "id": "blank_test",
                "required_paths": ["models/blank-test/repo"],
                "runtime_weight_policy": "platform_managed",
            }
        ],
    )

    def boom(*args, **kwargs):
        raise RuntimeError()

    manager._installer.run = boom  # type: ignore[assignment]
    try:
        job = manager.start("blank_test", "download", main_loop=loop)
        deadline = time.monotonic() + 10
        final = job
        while time.monotonic() < deadline:
            final = manager.get(job["id"])
            if final["state"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
    finally:
        loop.call_soon_threadsafe(loop.stop)

    assert final["state"] == "failed"
    assert final["message"] == "任务失败（RuntimeError）"
    assert final["error"] == "任务失败（RuntimeError）"


def _pid_is_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == 259)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def _wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_index_tts_2_5_checkpoint_snapshot_keeps_qwen_emotion_weights():
    resource = next(
        resource
        for resource in MODEL_INSTALL_PLANS["index_tts_2_5"]["resources"]
        if resource.get("repo_id") == "IndexTeam/IndexTTS-2.5"
    )

    assert resource["kind"] == "hf_snapshot_local"
    assert resource["target"] == "models/index-tts-2_5/checkpoints"
    assert "ignore_patterns" not in resource
    assert ModelInstaller._matches_resource_patterns(
        "qwen0.6bemo4-merge/model.safetensors", resource
    ) is True
    assert ModelInstaller._matches_resource_patterns(
        "qwen0.6bemo4-merge/tokenizer.json", resource
    ) is True


def test_index_tts_2_5_w2v_bert_download_excludes_conformer_shaw():
    def w2v_resource(model_id: str) -> dict:
        return next(
            resource
            for resource in MODEL_INSTALL_PLANS[model_id]["resources"]
            if resource.get("repo_id") == "facebook/w2v-bert-2.0"
        )

    for model_id in ("index_tts_2", "index_tts_2_5"):
        resource = w2v_resource(model_id)
        assert resource["allow_patterns"] == ["*.json", "model.safetensors"]
        assert "conformer_shaw.pt" in resource["ignore_patterns"]
        assert ModelInstaller._matches_resource_patterns("config.json", resource) is True
        assert ModelInstaller._matches_resource_patterns("preprocessor_config.json", resource) is True
        assert ModelInstaller._matches_resource_patterns("model.safetensors", resource) is True
        # 2.16 GiB 的训练产物绝不进入下载清单
        assert ModelInstaller._matches_resource_patterns("conformer_shaw.pt", resource) is False
        assert ModelInstaller._matches_resource_patterns("pytorch_model.bin", resource) is False
        # IndexTTS 2.5 走 hf_snapshot_local，也必须有 ModelScope 加速映射
        assert resource["modelscope"]["repo_id"] == "facebook/w2v-bert-2.0"


def test_hf_snapshot_local_forwards_pattern_filters_and_mirror(tmp_path, monkeypatch):
    from app.services.model_source import ModelSourceConfig

    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": True})
    captured: dict[str, object] = {}
    messages: list[str] = []

    def snapshot_download(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(installer, "_hf_module", lambda: (None, snapshot_download))
    monkeypatch.setattr(installer, "_hf_repo_total_bytes", lambda resource: None)

    installer._download_hf_snapshot_local(
        {
            "kind": "hf_snapshot_local",
            "repo_id": "facebook/w2v-bert-2.0",
            "revision": "da985ba0987f70aaeb84a80f2851cfac8c697a7b",
            "target": "models/index-tts-2_5/checkpoints/hf_cache/w2v-bert-2.0",
            "allow_patterns": ["*.json", "model.safetensors"],
            "ignore_patterns": ["conformer_shaw.pt", "*.pt", "*.ckpt", "*.bin"],
        },
        lambda event: messages.append(event.message),
    )

    assert captured["allow_patterns"] == ["*.json", "model.safetensors"]
    assert captured["ignore_patterns"] == ["conformer_shaw.pt", "*.pt", "*.ckpt", "*.bin"]
    assert captured["endpoint"] == "https://hf-mirror.com"
    assert any("镜像（https://hf-mirror.com）" in message for message in messages), messages
    # 日志不再在开启镜像时误报为直连官方 Hugging Face
    assert not any("从 Hugging Face 下载 facebook/w2v-bert-2.0" in message for message in messages)


def test_cancel_running_job_kills_process_tree_and_marks_cancelled_fast(tmp_path, monkeypatch):
    model_id = "cancel_process_tree_test"
    follow_up_id = "cancel_follow_up_test"
    pidfile = tmp_path / "pids.txt"
    script = (
        "import os, pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}')\n"
        "time.sleep(60)\n"
    )
    venv_dir = tmp_path / "services/cancel-tree-test/.venv"
    python_exe = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python_exe.parent.mkdir(parents=True)
    python_exe.write_bytes(b"python")
    (venv_dir / "pyvenv.cfg").write_text("home = test", encoding="utf-8")
    monkeypatch.setitem(
        MODEL_INSTALL_PLANS,
        model_id,
        {
            "installation_marker": f"runtime/model-install-state/{model_id}.json",
            "environment": {
                "venv_dir": "services/cancel-tree-test/.venv",
                "setup_commands": [[sys.executable, "-c", script, str(pidfile)]],
            },
            "resources": [],
        },
    )
    monkeypatch.setitem(
        MODEL_INSTALL_PLANS,
        follow_up_id,
        {
            "installation_marker": f"runtime/model-install-state/{follow_up_id}.json",
            "resources": [],
        },
    )
    catalog = [
        {"id": model_id, "required_paths": [], "runtime_weight_policy": "platform_managed"},
        {"id": follow_up_id, "required_paths": [], "runtime_weight_policy": "platform_managed"},
    ]
    manager = ModelInstallManager(tmp_path, catalog)
    job = manager.start(model_id, "download")
    assert _wait_until(pidfile.exists, timeout=15), "子进程树未成功启动"
    pids = [int(value) for value in pidfile.read_text(encoding="utf-8").split()]
    assert all(_pid_is_alive(pid) for pid in pids)

    started = time.monotonic()
    cancelled = manager.cancel(job["id"])
    elapsed = time.monotonic() - started

    assert cancelled is not None
    assert cancelled["state"] == "cancelled"
    assert cancelled["message"] == "已取消安装"
    assert elapsed < 2.0, f"取消耗时过长: {elapsed:.2f}s"
    assert _wait_until(lambda: all(not _pid_is_alive(pid) for pid in pids), timeout=1.0)

    # 取消后队列恢复可操作：立即提交下一个任务能正常跑完
    follow_up = manager.start(follow_up_id, "download")
    assert _wait_until(
        lambda: (manager.get(follow_up["id"]) or {}).get("state") == "succeeded",
        timeout=10,
    ), manager.get(follow_up["id"])


def test_cancel_download_job_kills_isolated_worker_process(tmp_path, monkeypatch):
    import socket
    import threading

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    port = server.getsockname()[1]
    connected = threading.Event()
    stop = threading.Event()

    def serve() -> None:
        server.settimeout(10.0)
        try:
            conn, _ = server.accept()
        except OSError:
            return
        connected.set()
        try:
            conn.settimeout(0.2)
            while not stop.is_set():
                try:
                    if not conn.recv(4096):
                        break
                except socket.timeout:
                    continue
                except OSError:
                    break
        finally:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    model_id = "cancel_download_worker_test"
    monkeypatch.setitem(
        MODEL_INSTALL_PLANS,
        model_id,
        {
            "installation_marker": f"runtime/model-install-state/{model_id}.json",
            "resources": [
                {
                    "kind": "url_zip_extract",
                    "url": f"http://127.0.0.1:{port}/slow.zip",
                    "cache_path": "runtime/model-download-cache/slow.zip",
                    "target": "runtime/slow-download-target",
                    "marker": "done.txt",
                }
            ],
        },
    )
    manager = ModelInstallManager(
        tmp_path,
        [{"id": model_id, "required_paths": [], "runtime_weight_policy": "platform_managed"}],
    )
    try:
        job = manager.start(model_id, "download")
        assert connected.wait(timeout=15), "下载子进程未连接到测试服务器"

        def active_download_pids() -> list[int]:
            token = manager._active_cancel
            if token is None:
                return []
            with token._lock:
                return [process.pid for process in token._processes]

        assert _wait_until(lambda: bool(active_download_pids()), timeout=5)
        worker_pids = active_download_pids()
        assert all(_pid_is_alive(pid) for pid in worker_pids)

        started = time.monotonic()
        cancelled = manager.cancel(job["id"])
        elapsed = time.monotonic() - started

        assert cancelled is not None
        assert cancelled["state"] == "cancelled"
        assert elapsed < 2.0, f"取消耗时过长: {elapsed:.2f}s"
        assert _wait_until(
            lambda: all(not _pid_is_alive(pid) for pid in worker_pids), timeout=1.0
        )
    finally:
        stop.set()
        server.close()


def test_cancel_running_job_force_finishes_when_worker_does_not_stop(tmp_path, monkeypatch):
    import threading

    from app.services import model_installer as installer_module

    monkeypatch.setattr(installer_module, "INSTALL_CANCEL_SETTLE_TIMEOUT_SECONDS", 0.2)
    started = threading.Event()
    release = threading.Event()
    manager = ModelInstallManager(
        tmp_path,
        [{"id": "stuck_worker_test", "required_paths": [], "runtime_weight_policy": "platform_managed"}],
    )

    def blocking_run(*args, **kwargs):
        started.set()
        release.wait(timeout=10)

    manager._installer.run = blocking_run  # type: ignore[assignment]
    try:
        job = manager.start("stuck_worker_test", "download")
        assert started.wait(timeout=5)
        begin = time.monotonic()
        cancelled = manager.cancel(job["id"])
        elapsed = time.monotonic() - begin
        assert cancelled is not None
        assert cancelled["state"] == "cancelled"
        assert cancelled["message"] == "已取消安装"
        assert elapsed < 1.5
        release.set()
        assert _wait_until(lambda: manager._active_job_id is None, timeout=5)
        final = manager.get(job["id"])
        assert final["state"] == "cancelled"
    finally:
        release.set()


def test_index_tts_2_5_bigvgan_plan_excludes_training_artifacts():
    for model_id in ("index_tts_2", "index_tts_2_5"):
        resource = next(
            resource
            for resource in MODEL_INSTALL_PLANS[model_id]["resources"]
            if resource.get("repo_id") == "nvidia/bigvgan_v2_22khz_80band_256x"
        )
        assert resource["allow_patterns"] == ["config.json", "bigvgan_generator.pt"]
        assert "*discriminator*" in resource["ignore_patterns"]
        assert ModelInstaller._matches_resource_patterns("config.json", resource) is True
        assert ModelInstaller._matches_resource_patterns("bigvgan_generator.pt", resource) is True
        assert (
            ModelInstaller._matches_resource_patterns("bigvgan_discriminator_optimizer.pt", resource)
            is False
        )
        assert (
            ModelInstaller._matches_resource_patterns("bigvgan_generator_3msteps.pt", resource)
            is False
        )


def test_hf_repo_total_bytes_applies_ignore_patterns(tmp_path, monkeypatch):
    import huggingface_hub

    class FakeApi:
        def __init__(self, **kwargs):
            pass

        def list_repo_tree(self, **_kwargs):
            return [
                SimpleNamespace(path="config.json", size=10),
                SimpleNamespace(path="model.safetensors", size=100),
                SimpleNamespace(path="conformer_shaw.pt", size=999),
                SimpleNamespace(path="pytorch_model.bin", size=500),
            ]

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    installer = ModelInstaller(tmp_path)
    assert (
        installer._hf_repo_total_bytes(
            {
                "repo_id": "facebook/w2v-bert-2.0",
                "allow_patterns": ["*.json", "model.safetensors"],
                "ignore_patterns": ["conformer_shaw.pt", "*.pt", "*.ckpt", "*.bin"],
            }
        )
        == 110
    )


def test_modelscope_download_applies_include_and_ignore_patterns(tmp_path, monkeypatch):
    from app.services.model_source import ModelSourceConfig

    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": True})
    monkeypatch.setattr(
        installer,
        "_modelscope_repo_files",
        lambda repo_id, revision: [
            ("config.json", 10),
            ("model.safetensors", 100),
            ("conformer_shaw.pt", 999),
        ],
    )

    def fake_download_file(url, part, size, resume_from, on_progress):
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"x" * size)
        on_progress(size)
        return size

    monkeypatch.setattr(installer, "_download_modelscope_file", fake_download_file)
    installer._download_modelscope_snapshot(
        {
            "kind": "hf_snapshot_local",
            "repo_id": "facebook/w2v-bert-2.0",
            "target": "models/w2v-filter-test",
            "allow_patterns": ["*.json", "model.safetensors"],
            "ignore_patterns": ["conformer_shaw.pt", "*.pt", "*.ckpt", "*.bin"],
            "modelscope": {"repo_id": "facebook/w2v-bert-2.0", "revision": "master"},
        },
        lambda event: None,
    )

    target = tmp_path / "models/w2v-filter-test"
    assert (target / "config.json").is_file()
    assert (target / "model.safetensors").is_file()
    assert not (target / "conformer_shaw.pt").exists()


def test_hf_snapshot_local_progress_ignores_cache_and_unmatched_files(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    target = tmp_path / "models/index-tts-2_5/checkpoints/hf_cache/bigvgan"
    total = 110

    def snapshot_download(**kwargs):
        target.mkdir(parents=True, exist_ok=True)
        (target / "config.json").write_bytes(b"x" * 10)
        (target / "bigvgan_generator.pt").write_bytes(b"y" * 100)
        # 模拟 .incomplete 临时文件与同一共享目录里其它模型的大文件
        cache_dir = target / ".cache/huggingface/download"
        cache_dir.mkdir(parents=True)
        (cache_dir / "huge.incomplete").write_bytes(b"z" * 999)
        (target / "unrelated.bin").write_bytes(b"w" * 500)

    monkeypatch.setattr(installer, "_hf_module", lambda: (None, snapshot_download))
    monkeypatch.setattr(installer, "_hf_repo_total_bytes", lambda resource: total)
    events = []
    installer._download_hf_snapshot_local(
        {
            "kind": "hf_snapshot_local",
            "repo_id": "nvidia/bigvgan_v2_22khz_80band_256x",
            "revision": "633ff708ed5b74903e86ff1298cf4a98e921c513",
            "target": "models/index-tts-2_5/checkpoints/hf_cache/bigvgan",
            "allow_patterns": ["config.json", "bigvgan_generator.pt"],
            "ignore_patterns": ["*discriminator*", "*3msteps*"],
        },
        events.append,
    )

    completed = events[-1]
    assert completed.fraction == 1.0
    assert completed.transferred_bytes == total
    assert completed.total_bytes == total
    assert "完成" in completed.message


def test_hf_resource_subprocess_prefers_model_service_venv_over_gateway(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": True})
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    model_python = (
        tmp_path
        / "services"
        / "index-tts-2_5-service"
        / ".venv"
        / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )
    model_python.parent.mkdir(parents=True)
    model_python.write_bytes(b"")
    installer._model_python_path = model_python
    # 模拟 Gateway 当前解释器没有 huggingface_hub，模型服务 venv 里有
    monkeypatch.setattr(
        installer,
        "_python_has_module",
        lambda python, module: Path(python) == model_python,
    )
    resource = {
        "kind": "hf_snapshot_local",
        "repo_id": "funasr/campplus",
        "revision": "e4b6ede7ce16997aff4ae69fbca1f0175e2dafede",
        "target": "models/index-tts-2_5/checkpoints/hf_cache",
    }
    assert installer._resource_download_python(resource) == str(model_python)

    recorded: dict = {}

    def fake_popen(args, **kwargs):
        recorded["args"] = list(args)
        recorded["env"] = dict(kwargs.get("env") or {})
        raise OSError("stop before launch")

    monkeypatch.setattr("app.services.model_installer.subprocess.Popen", fake_popen)
    with pytest.raises(ModelInstallError, match="无法启动资源下载子进程"):
        installer._download_resource_in_subprocess(resource, lambda event: None)
    assert recorded["args"][0] == str(model_python)
    assert Path(recorded["args"][1]).name == "model_download_worker.py"

    worker_env = recorded["env"]
    assert worker_env["PYTHONUTF8"] == "1"
    assert worker_env["PYTHONIOENCODING"] == "utf-8"
    assert worker_env["PYTHONUNBUFFERED"] == "1"
    assert worker_env["TQDM_DISABLE"] == "1"
    assert worker_env["HF_HUB_DISABLE_PROGRESS_BARS"] == "1"
    gateway_root = Path(__file__).resolve().parents[1]
    assert worker_env["PYTHONPATH"].split(os.pathsep)[0] == str(gateway_root)
    assert worker_env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert worker_env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert worker_env["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert worker_env["MODELSCOPE_DOMAIN"] == "www.modelscope.cn"
    no_proxy = worker_env.get("NO_PROXY", "") + "," + worker_env.get("no_proxy", "")
    assert "hf-mirror.com" in no_proxy
    assert "www.modelscope.cn" in no_proxy


def test_hf_resource_python_falls_back_to_other_service_venv_when_model_venv_missing(
    tmp_path, monkeypatch
):
    installer = ModelInstaller(tmp_path)
    fallback_python = (
        tmp_path
        / "services"
        / "voxcpm-service"
        / ".venv"
        / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )
    fallback_python.parent.mkdir(parents=True)
    fallback_python.write_bytes(b"")
    monkeypatch.setattr(
        installer,
        "_python_has_module",
        lambda python, module: Path(python) == fallback_python,
    )
    chosen = installer._resource_download_python({"kind": "hf_snapshot_cache"})
    assert chosen == str(fallback_python)
    # 非 HF 资源（ModelScope / 普通 URL）保持使用 Gateway 解释器
    assert installer._resource_download_python({"kind": "modelscope_cache"}) == sys.executable
    assert installer._resource_download_python({"kind": "url_zip_extract"}) == sys.executable


def test_index_tts_2_5_mirror_resources_use_hf_mirror_endpoint():
    mirror_resources = [
        resource
        for resource in MODEL_INSTALL_PLANS["index_tts_2_5"]["resources"]
        if resource["repo_id"] in ("funasr/campplus", "nvidia/bigvgan_v2_22khz_80band_256x")
    ]
    assert len(mirror_resources) == 2
    installer = ModelInstaller(Path("."))
    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": True})
    for resource in mirror_resources:
        assert installer._modelscope_mapping(resource) is None
        assert installer._hf_source_kwargs() == {"endpoint": "https://hf-mirror.com"}


def test_download_worker_env_clears_stale_mirror_when_acceleration_disabled(tmp_path, monkeypatch):
    installer = ModelInstaller(tmp_path)
    installer._source_config = ModelSourceConfig.from_mapping({"modelscope_enabled": False})
    monkeypatch.setenv("HF_ENDPOINT", "https://stale-mirror.example")
    monkeypatch.setenv("MODELSCOPE_DOMAIN", "stale.example")
    env = installer._download_worker_env()
    assert "HF_ENDPOINT" not in env
    assert "MODELSCOPE_DOMAIN" not in env
    assert env["PYTHONUTF8"] == "1"
    assert env["TQDM_DISABLE"] == "1"


def test_manager_shutdown_kills_active_download_worker_process(tmp_path, monkeypatch):
    import socket
    import threading

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    port = server.getsockname()[1]
    connected = threading.Event()
    stop = threading.Event()

    def serve() -> None:
        server.settimeout(10.0)
        try:
            conn, _ = server.accept()
        except OSError:
            return
        connected.set()
        try:
            stop.wait(30.0)
        finally:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    model_id = "shutdown_download_worker_test"
    monkeypatch.setitem(
        MODEL_INSTALL_PLANS,
        model_id,
        {
            "installation_marker": f"runtime/model-install-state/{model_id}.json",
            "resources": [
                {
                    "kind": "url_zip_extract",
                    "url": f"http://127.0.0.1:{port}/slow.zip",
                    "cache_path": "runtime/model-download-cache/shutdown-slow.zip",
                    "target": "runtime/shutdown-slow-target",
                    "marker": "done.txt",
                }
            ],
        },
    )
    manager = ModelInstallManager(
        tmp_path,
        [{"id": model_id, "required_paths": [], "runtime_weight_policy": "platform_managed"}],
    )
    try:
        job = manager.start(model_id, "download")
        assert connected.wait(timeout=15), "下载子进程未连接到测试服务器"

        def active_download_pids() -> list[int]:
            token = manager._active_cancel
            if token is None:
                return []
            with token._lock:
                return [process.pid for process in token._processes]

        assert _wait_until(lambda: bool(active_download_pids()), timeout=5)
        worker_pids = active_download_pids()
        assert all(_pid_is_alive(pid) for pid in worker_pids)

        manager.shutdown()
        assert all(not _pid_is_alive(pid) for pid in worker_pids)
        # 关闭后拒绝新任务，排队中的任务标记为已取消
        assert manager.get(job["id"])["state"] == "cancelled"
        with pytest.raises(ModelInstallError, match="服务正在关闭"):
            manager.start(model_id, "download")
    finally:
        stop.set()
        server.close()
