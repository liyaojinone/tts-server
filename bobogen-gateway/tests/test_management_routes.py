from fastapi.testclient import TestClient
import time


class _FakeTokenProtector:
    def protect(self, plaintext: bytes) -> bytes:
        return b"encrypted:" + plaintext[::-1]

    def unprotect(self, ciphertext: bytes) -> bytes:
        return ciphertext.removeprefix(b"encrypted:")[::-1]


def test_pip_probe_uses_advertised_presets_and_only_ranks_reachable_sources(monkeypatch):
    from app.main import create_app
    from app.routers import management

    client = TestClient(create_app())
    config = client.get("/api/model-source-config").json()
    first, second = [preset["url"] for preset in config["pip_presets"][:2]]

    def probe(urls):
        assert urls == [first, second]
        return [{"url": first, "ok": False}, {"url": second, "ok": True, "bytes_per_second": 1000}]

    monkeypatch.setattr(management, "probe_indexes", probe)
    route = "/api/model-source-config/pip-probe"
    response = client.post(route, json={"urls": [first, second, second]})
    assert response.status_code == 200
    assert response.json()["ranked"] == [second]
    assert client.post(route, json={"urls": ["https://example.invalid/simple/"]}).status_code == 400


def test_management_page_is_served_by_gateway():
    from app.main import create_app

    client = TestClient(create_app())

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "模型服务" in response.text
    assert "http://127.0.0.1:6006/" in response.text
    assert "model-list" in response.text
    assert "版本 / 规模" in response.text
    assert "官方来源" in response.text
    assert 'data-operation="download"' in response.text
    assert 'data-operation="repair"' in response.text
    assert "安装器将在下一阶段接入" not in response.text
    assert "Hugging Face 授权" in response.text
    assert "/api/model-credentials/huggingface" in response.text
    assert "https://huggingface.co/settings/tokens" in response.text


def test_management_catalog_contains_all_configured_local_models_and_repository_links():
    from app.main import create_app
    from app.config import load_provider_configs
    from app.routers.management import MODEL_CATALOG

    client = TestClient(create_app())

    response = client.get("/api/model-services/catalog")

    assert response.status_code == 200
    payload = response.json()
    assert payload["service"]["name"] == "模型服务"
    models = payload["models"]
    configured_ids = {provider.model_id or provider.provider_id for provider in load_provider_configs()}
    assert {model["id"] for model in MODEL_CATALOG} == configured_ids
    assert {model["id"] for model in models} == {
        "cosyvoice2",
        "gpt_sovits_v2pro",
        "index_tts_2",
        "index_tts_2_5",
        "qwen3_tts",
        "zipvoice_distill",
        "voxcpm2",
        "stable_audio_3_small_sfx",
        "stable_audio_3_small_music",
        "stable_audio_3_medium",
        "qwen3_asr_0_6b",
        "qwen3_asr_1_7b",
        "qwen3_forced_aligner_0_6b",
        "campplus_speaker_diarization",
        "tiger-dnr",
    }
    for model in models:
        assert model["official_repo"].startswith("https://")
        assert model["purpose"]
        assert model["task"]
        assert model["version"]
        assert model["weight_size"]
        assert model["disk_estimate"]
        assert model["resource_root"]
        assert isinstance(model["service_port"], int)
        assert isinstance(model["source_platforms"], list)
        assert model["source_support"] in {"full", "mixed", "partial", "conditional", "unknown"}

    assert next(model for model in models if model["id"] == "voxcpm2")["parameter_size"] == "2B"
    assert next(model for model in models if model["id"] == "stable_audio_3_small_sfx")["parameter_size"] == "0.6B"
    assert next(model for model in models if model["id"] == "stable_audio_3_medium")["parameter_size"] == "2B"
    assert next(model for model in models if model["id"] == "qwen3_asr_1_7b")["weight_size"] == "约 4.7 GB"
    assert next(model for model in models if model["id"] == "gpt_sovits_v2pro")["parameter_size"] == "133M + 77M"
    assert next(model for model in models if model["id"] == "campplus_speaker_diarization")["parameter_size"] == "7.2M"
    assert next(model for model in models if model["id"] == "tiger-dnr")["parameter_size"] == "4.22M"

    qwen = next(model for model in MODEL_CATALOG if model["id"] == "qwen3_asr_0_6b")
    assert qwen["resource_root"] == "models/qwen3-asr/repo"
    assert qwen["runtime_weight_policy"] == "upstream_managed"
    assert qwen["required_paths"] == [
        "models/qwen3-asr/repo",
    ]
    assert qwen["installation_environment"].endswith(
        "services/qwen3-asr-service/.venv/Scripts/python.exe"
    )
    assert qwen["installation_marker"].endswith(
        "runtime/model-install-state/qwen3_asr_0_6b.json"
    )

    aligner = next(model for model in MODEL_CATALOG if model["id"] == "qwen3_forced_aligner_0_6b")
    assert aligner["resource_root"] == "models/qwen3-asr/repo"
    assert aligner["runtime_weight_policy"] == "upstream_managed"
    assert aligner["required_paths"] == [
        "models/qwen3-asr/repo",
    ]
    assert aligner["installation_environment"].endswith(
        "services/qwen3-asr-service/.venv-aligner/Scripts/python.exe"
    )



def test_cosyvoice_catalog_requires_install_receipt():
    from app.routers.management import MODEL_CATALOG

    cosyvoice = next(model for model in MODEL_CATALOG if model["id"] == "cosyvoice2")
    assert cosyvoice["installation_environment"].endswith(
        "services/cosyvoice-service/.venv/Scripts/python.exe"
    )
    assert cosyvoice["installation_marker"].endswith(
        "runtime/model-install-state/cosyvoice2.json"
    )


    voxcpm = next(model for model in MODEL_CATALOG if model["id"] == "voxcpm2")
    assert voxcpm["installation_environment"].endswith(
        "services/voxcpm-service/.venv/Scripts/python.exe"
    )
    assert voxcpm["installation_marker"].endswith("runtime/model-install-state/voxcpm2.json")

    gptsovits = next(model for model in MODEL_CATALOG if model["id"] == "gpt_sovits_v2pro")
    assert gptsovits["weight_size"] == "约 3 GB"
    assert gptsovits["installation_environment"].endswith(
        "services/gptsovits-service/.venv/Scripts/python.exe"
    )
    assert gptsovits["installation_marker"].endswith(
        "runtime/model-install-state/gpt_sovits_v2pro.json"
    )
    assert "services/gptsovits-service/.venv/ffmpeg" in gptsovits["required_paths"]

    cosyvoice = next(model for model in MODEL_CATALOG if model["id"] == "cosyvoice2")
    assert "services/cosyvoice-service/.venv/ffmpeg" in cosyvoice["required_paths"]

    for model_id in (
        "stable_audio_3_small_sfx",
        "stable_audio_3_small_music",
        "stable_audio_3_medium",
    ):
        stable_audio = next(model for model in MODEL_CATALOG if model["id"] == model_id)
        assert stable_audio["installation_environment"].endswith(
            "services/stable-audio3-service/.venv/Scripts/python.exe"
        )
        assert stable_audio["installation_marker"].endswith(
            f"runtime/model-install-state/{model_id}.json"
        )
        assert "需检测 Hugging Face 缓存" not in stable_audio["disk_estimate"]

    indextts = next(model for model in MODEL_CATALOG if model["id"] == "index_tts_2")
    assert indextts["installation_environment"].endswith(
        "services/index-tts-service/.venv/Scripts/python.exe"
    )
    assert indextts["installation_marker"].endswith(
        "runtime/model-install-state/index_tts_2.json"
    )
    assert (
        "models/index-tts/checkpoints/qwen0.6bemo4-merge/model.safetensors"
        in indextts["required_paths"]
    )
    assert (
        "models/index-tts/hf-home/hub/models--facebook--w2v-bert-2.0/snapshots/da985ba0987f70aaeb84a80f2851cfac8c697a7b/model.safetensors"
        in indextts["required_paths"]
    )

    indextts_25 = next(model for model in MODEL_CATALOG if model["id"] == "index_tts_2_5")
    assert (
        "models/index-tts-2_5/checkpoints/qwen0.6bemo4-merge/model.safetensors"
        in indextts_25["required_paths"]
    )

    campplus = next(model for model in MODEL_CATALOG if model["id"] == "campplus_speaker_diarization")
    assert campplus["weight_size"] == "约 400 MB"
    assert campplus["installation_environment"].endswith(
        "services/speaker-diarization-service/.venv/Scripts/python.exe"
    )
    assert campplus["installation_marker"].endswith(
        "runtime/model-install-state/campplus_speaker_diarization.json"
    )
    assert (
        "models/speaker-diarization/modelscope-cache/models/damo--speech_campplus_sv_zh-cn_16k-common/snapshots/master/campplus_cn_common.bin"
        in campplus["required_paths"]
    )
    assert (
        "models/speaker-diarization/modelscope-cache/models/damo--speech_fsmn_vad_zh-cn-16k-common-pytorch/snapshots/v2.0.2/model.pb"
        in campplus["required_paths"]
    )

    tiger = next(model for model in MODEL_CATALOG if model["id"] == "tiger-dnr")
    assert tiger["installation_environment"].endswith(
        "services/tiger-dnr-service/.venv/Scripts/python.exe"
    )
    assert tiger["installation_marker"].endswith(
        "runtime/model-install-state/tiger-dnr.json"
    )
    assert (
        "services/tiger-dnr-service/.venv/ffmpeg/ffmpeg.exe" in tiger["required_paths"]
    )


def test_qwen_shared_repository_does_not_mark_unselected_variants_as_installed(
    monkeypatch, tmp_path
):
    import app.routers.management as management
    from app.routers.management import _detect_model

    monkeypatch.setattr(management, "REPO_ROOT", tmp_path)
    installer_log = tmp_path / "model-installer.log"
    installer_log.write_text(
        "[2026-09-14T00:00:00+00:00] [qwen3_asr_0_6b] 模型资源已准备完成\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(management, "INSTALLER_LOG", installer_log)

    (tmp_path / "models/qwen3-asr/repo").mkdir(parents=True)
    (tmp_path / "models/qwen3-asr/repo/README.md").write_text("official source", encoding="utf-8")
    small_python = tmp_path / "services/qwen3-asr-service/.venv/Scripts/python.exe"
    small_python.parent.mkdir(parents=True)
    small_python.write_bytes(b"python")
    small_site_packages = tmp_path / "services/qwen3-asr-service/.venv/Lib/site-packages"
    (small_site_packages / "uvicorn").mkdir(parents=True)
    (small_site_packages / "fastapi").mkdir()
    weights_dir = tmp_path / "runtime/model-install-state"
    weights_dir.mkdir(parents=True)
    (weights_dir / "qwen3_asr_0_6b.weights.json").write_text(
        '{"model_id": "qwen3_asr_0_6b", "weights_prefetched": true}',
        encoding="utf-8",
    )

    models = {model["id"]: model for model in management.MODEL_CATALOG}
    small = _detect_model(models["qwen3_asr_0_6b"])
    large = _detect_model(models["qwen3_asr_1_7b"])
    aligner = _detect_model(models["qwen3_forced_aligner_0_6b"])

    assert small["status"] == "ready"
    assert large["status"] != "ready"
    assert aligner["status"] != "ready"
    assert any("model-install-state/qwen3_asr_1_7b.json" in path for path in large["missing_paths"])
    assert any("qwen3_asr_1_7b.weights.json" in path for path in large["missing_paths"])
    assert any(
        "qwen3-asr-service/.venv-aligner/Scripts/python.exe" in path
        for path in aligner["missing_paths"]
    )

def test_model_source_config_route_defaults_to_off_and_updates_project_config(tmp_path):
    from app.main import create_app
    from app.services.model_source import ModelSourceConfigStore

    app = create_app()
    store = ModelSourceConfigStore(tmp_path / "model-source-config.json")
    app.state.model_source_config_store = store
    app.state.process_manager.source_config_store = store
    app.state.model_install_manager._source_config_store = store
    client = TestClient(app)

    initial = client.get("/api/model-source-config")
    assert initial.status_code == 200
    assert initial.json()["config"] == {
        "modelscope_enabled": False,
        "pip_mirror_enabled": False,
        "hf_endpoint": None,
        "modelscope_domain": None,
        "pip_index_url": None,
        # 兼容旧版内置管理页的只读字段。
        "enabled": False,
    }

    # 只开模型镜像：地址缺省走内置镜像，pip 开关保持关闭。
    updated = client.put("/api/model-source-config", json={"modelscope_enabled": True})
    assert updated.status_code == 200
    assert updated.json()["config"] == {
        "modelscope_enabled": True,
        "pip_mirror_enabled": False,
        "hf_endpoint": "https://hf-mirror.com",
        "modelscope_domain": "www.modelscope.cn",
        "pip_index_url": None,
        # 兼容旧版内置管理页：enabled 跟随模型镜像开关。
        "enabled": True,
    }
    assert updated.json()["restart_required"] is True

    # 只开 pip 镜像：不影响已配置的模型镜像端点。
    preset_index = initial.json()["pip_presets"][0]["url"]
    rejected = client.put(
        "/api/model-source-config",
        json={"pip_mirror_enabled": True, "pip_index_url": "https://pypi.example.com/simple/"},
    )
    assert rejected.status_code == 400
    pip_only = client.put(
        "/api/model-source-config",
        json={"pip_mirror_enabled": True, "pip_index_url": preset_index},
    )
    assert pip_only.status_code == 200
    assert pip_only.json()["config"]["pip_index_url"] == preset_index
    assert pip_only.json()["config"]["modelscope_enabled"] is True
    assert pip_only.json()["config"]["hf_endpoint"] == "https://hf-mirror.com"

    custom = client.put(
        "/api/model-source-config",
        json={"hf_endpoint": "https://mirror.example.com/", "modelscope_domain": "www.modelscope.cn"},
    )
    assert custom.status_code == 200
    assert custom.json()["config"]["hf_endpoint"] == "https://mirror.example.com"

    invalid = client.put(
        "/api/model-source-config",
        json={"pip_mirror_enabled": True, "pip_index_url": "not-a-url"},
    )
    assert invalid.status_code == 400

    # 只关模型镜像：pip 设置原样保留。
    disabled = client.put("/api/model-source-config", json={"modelscope_enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["config"]["modelscope_enabled"] is False
    assert disabled.json()["config"]["pip_mirror_enabled"] is True
    assert disabled.json()["config"]["pip_index_url"] == preset_index
    assert disabled.json()["config"]["hf_endpoint"] is None


def test_model_services_endpoints_follow_model_source_config(tmp_path, monkeypatch):
    from app.main import create_app
    from app.services.model_source import ModelSourceConfigStore

    # 本机 runtime/model-source-config.json 可能已启用镜像，替换成临时 store 保证隔离
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    app = create_app()
    store = ModelSourceConfigStore(tmp_path / "model-source-config.json")
    app.state.model_source_config_store = store
    app.state.process_manager.source_config_store = store
    app.state.model_install_manager._source_config_store = store
    client = TestClient(app)

    updated = client.put(
        "/api/model-source-config",
        json={"modelscope_enabled": True, "hf_endpoint": "https://mirror.example.com"},
    )
    assert updated.status_code == 200

    status_models = client.get("/api/model-services/status").json()["models"]
    catalog_models = client.get("/api/model-services/catalog").json()["models"]
    assert status_models and catalog_models
    assert {model["configured_endpoint"] for model in status_models} == {
        "https://mirror.example.com"
    }
    assert {model["configured_endpoint"] for model in catalog_models} == {
        "https://mirror.example.com"
    }

    # 只开 pip 镜像不能影响模型权重来源：configured_endpoint 仍是官方站
    client.put("/api/model-source-config", json={"pip_mirror_enabled": True, "modelscope_enabled": False})
    pip_only_models = client.get("/api/model-services/status").json()["models"]
    assert {model["configured_endpoint"] for model in pip_only_models} == {
        "https://huggingface.co"
    }

    # 关闭模型镜像后回退到环境变量；环境变量也没有时回退官方站
    client.put("/api/model-source-config", json={"modelscope_enabled": False})
    fallen_back = client.get("/api/model-services/status").json()["models"]
    assert {model["configured_endpoint"] for model in fallen_back} == {
        "https://huggingface.co"
    }

    monkeypatch.setenv("HF_ENDPOINT", "https://env-mirror.example.com")
    env_models = client.get("/api/model-services/catalog").json()["models"]
    assert {model["configured_endpoint"] for model in env_models} == {
        "https://env-mirror.example.com"
    }


def test_catalog_payload_includes_mirror():
    from app.main import create_app

    client = TestClient(create_app())
    response = client.get("/api/model-services/catalog")

    assert response.status_code == 200
    models = {model["id"]: model for model in response.json()["models"]}

    # 客户端只读这份能力数据，不写死模型 id。
    for model in models.values():
        mirror = model["mirror"]
        assert mirror["level"] in {"full", "partial", "none"}
        assert isinstance(mirror["channels"], list)
        assert isinstance(mirror["limitations"], list)

    full = models["tiger-dnr"]["mirror"]
    assert full["level"] == "full"
    assert full["channels"] == ["huggingface", "pip"]
    assert full["limitations"] == []

    partial = models["campplus_speaker_diarization"]["mirror"]
    assert partial["level"] == "partial"
    # 权重本身来自 ModelScope（国内源），pip 依赖走镜像，因此标注为部分加速。
    assert partial["channels"] == ["modelscope", "pip"]
    assert partial["limitations"]

    # 有 ModelScope 等价仓库的模型额外标注 modelscope 通道（开关开启时优先走国内源）。
    qwen = models["qwen3_asr_0_6b"]["mirror"]
    assert qwen["level"] == "full"
    assert qwen["channels"] == ["modelscope", "huggingface", "pip"]


def test_status_payload_includes_mirror():
    from app.main import create_app

    client = TestClient(create_app())
    response = client.get("/api/model-services/status")

    assert response.status_code == 200
    models = {model["id"]: model for model in response.json()["models"]}
    assert models["campplus_speaker_diarization"]["mirror"]["level"] == "partial"
    assert models["qwen3_asr_0_6b"]["mirror"]["level"] == "full"


def test_huggingface_credential_routes_only_expose_masked_token_metadata(tmp_path):
    from app.main import create_app
    from app.services.huggingface_token import HuggingFaceTokenStore

    app = create_app()
    app.state.huggingface_token_store = HuggingFaceTokenStore(
        tmp_path / "huggingface-token.bin", protector=_FakeTokenProtector()
    )
    client = TestClient(app)

    initial = client.get("/api/model-credentials/huggingface")
    assert initial.status_code == 200
    assert initial.json()["credential"] == {"configured": False, "token_suffix": None}

    token = "hf_example_secret_1234"
    saved = client.put("/api/model-credentials/huggingface", json={"token": token})
    assert saved.status_code == 200
    assert saved.json()["credential"] == {"configured": True, "token_suffix": "1234"}
    assert token not in saved.text

    fetched = client.get("/api/model-credentials/huggingface")
    assert fetched.status_code == 200
    assert fetched.json()["credential"] == {"configured": True, "token_suffix": "1234"}
    assert token not in fetched.text

    deleted = client.delete("/api/model-credentials/huggingface")
    assert deleted.status_code == 200
    assert deleted.json()["credential"] == {"configured": False, "token_suffix": None}


def test_gated_model_download_requires_saved_huggingface_token(tmp_path):
    from app.main import create_app
    from app.services.huggingface_token import HuggingFaceTokenStore

    app = create_app()
    app.state.huggingface_token_store = HuggingFaceTokenStore(
        tmp_path / "huggingface-token.bin", protector=_FakeTokenProtector()
    )
    app.state.model_install_manager._huggingface_token_store = app.state.huggingface_token_store
    client = TestClient(app)

    response = client.post("/api/model-services/stable_audio_3_small_sfx/download")

    assert response.status_code == 400
    assert "Hugging Face Token" in response.json()["detail"]




def test_management_status_exposes_detection_and_console_data():
    from app.main import create_app

    client = TestClient(create_app())

    status_response = client.get("/api/model-services/status")
    logs_response = client.get("/api/model-services/logs?lines=5")

    assert status_response.status_code == 200
    status_payload = status_response.json()
    assert status_payload["service"]["status"] in {"running", "ready"}
    assert status_payload["models"]
    for model in status_payload["models"]:
        assert model["status"] in {"ready", "partial", "missing", "incomplete"}
        assert isinstance(model["missing_paths"], list)

    assert logs_response.status_code == 200
    logs_payload = logs_response.json()
    assert logs_payload["lines"] == 5
    assert isinstance(logs_payload["content"], str)


def test_management_installation_logs_do_not_mix_gateway_request_logs(monkeypatch, tmp_path):
    import app.routers.management as management
    from app.main import create_app

    installer_log = tmp_path / "model-installer.log"
    gateway_log = tmp_path / "gateway.log"
    installer_log.write_text("[model] downloading weights\n", encoding="utf-8")
    gateway_log.write_text('INFO: GET /api/model-services/status 200 OK\n', encoding="utf-8")
    monkeypatch.setattr(management, "INSTALLER_LOG", installer_log)
    monkeypatch.setattr(management, "GATEWAY_LOG", gateway_log)
    client = TestClient(create_app())

    response = client.get("/api/model-services/logs?lines=5")

    assert response.status_code == 200
    assert response.json()["content"] == "[model] downloading weights"


def test_management_model_download_is_an_idempotent_background_job(monkeypatch):
    from app.config import REPO_ROOT
    from app.main import create_app
    from app.routers import management
    from app.services import model_installer

    # 该用例只验证任务编排的幂等早退，不依赖真实权重是否落盘
    monkeypatch.setattr(model_installer, "is_resource_path_ready", lambda root, path: True)
    monkeypatch.setattr(management, "is_resource_path_ready", lambda root, path: True)

    # 幂等早退要求存在完成记录，避免把半成品环境当成就绪
    marker = REPO_ROOT / "runtime/model-install-state/index_tts_2.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    created_marker = not marker.exists()
    marker.write_text("{}", encoding="utf-8")
    try:
        client = TestClient(create_app())

        response = client.post("/api/model-services/index_tts_2/download")

        assert response.status_code == 202
        job = response.json()["job"]
        assert job["model_id"] == "index_tts_2"
        assert job["operation"] == "download"

        deadline = time.monotonic() + 5
        final_job = job
        while time.monotonic() < deadline:
            final_job = client.get(f"/api/model-services/jobs/{job['id']}").json()["job"]
            if final_job["state"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)

        assert final_job["state"] == "succeeded"
        assert "无需重复下载" in "\n".join(final_job["logs"])
    finally:
        if created_marker:
            marker.unlink(missing_ok=True)


def test_management_model_download_queues_when_another_job_is_running():
    """R-09：已有任务在跑时，新请求返回 202 + queued，而不是 409。"""

    import threading

    from app.main import create_app

    app = create_app()
    manager = app.state.model_install_manager
    first_started = threading.Event()
    release = threading.Event()
    executed: list[str] = []

    def blocking_run(model, operation, progress, **kwargs):
        executed.append(model["id"])
        if model["id"] == "index_tts_2":
            first_started.set()
            assert release.wait(timeout=10), "测试未释放第一个任务"

    manager._installer.run = blocking_run  # type: ignore[assignment]
    client = TestClient(app)
    try:
        first = client.post("/api/model-services/index_tts_2/download")
        assert first.status_code == 202
        job = first.json()["job"]
        assert first_started.wait(timeout=10)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            running = client.get(f"/api/model-services/jobs/{job['id']}").json()["job"]
            if running["state"] == "running":
                break
            time.sleep(0.02)
        assert running["state"] == "running"
        assert running["queue_position"] is None

        second = client.post("/api/model-services/cosyvoice2/repair")
        assert second.status_code == 202
        queued = second.json()["job"]
        assert queued["state"] == "queued"
        assert queued["step"] == "queued"
        assert queued["queue_position"] == 1
        assert queued["model_id"] == "cosyvoice2"

        listed = {item["id"]: item for item in client.get("/api/model-services/jobs").json()["jobs"]}
        assert listed[queued["id"]]["queue_position"] == 1
        assert listed[running["id"]]["queue_position"] is None

        release.set()
        for job_id in (running["id"], queued["id"]):
            deadline = time.monotonic() + 10
            final = queued
            while time.monotonic() < deadline:
                final = client.get(f"/api/model-services/jobs/{job_id}").json()["job"]
                if final["state"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.02)
            assert final["state"] == "succeeded", final
            assert final["queue_position"] is None
        assert executed == ["index_tts_2", "cosyvoice2"]
    finally:
        release.set()


def test_management_model_actions_reject_unknown_models():
    from app.main import create_app

    client = TestClient(create_app())

    response = client.post("/api/model-services/not-a-model/repair")

    assert response.status_code == 404
    assert client.post("/api/model-services/f5_tts/install").status_code == 404


def test_resource_detection_rejects_empty_files_and_directories(tmp_path):
    from app.services.model_installer import is_resource_path_ready

    empty_file = tmp_path / "empty.bin"
    empty_file.touch()
    empty_directory = tmp_path / "empty-directory"
    empty_directory.mkdir()
    metadata_only_directory = tmp_path / "metadata-only-directory"
    metadata_only_directory.mkdir()
    (metadata_only_directory / ".cache").mkdir()
    (metadata_only_directory / ".cache" / "partial.metadata").write_text("partial", encoding="utf-8")
    ready_file = tmp_path / "ready.bin"
    ready_file.write_bytes(b"weights")
    ready_directory = tmp_path / "ready-directory"
    ready_directory.mkdir()
    (ready_directory / "config.json").write_text("{}", encoding="utf-8")

    assert not is_resource_path_ready(tmp_path, "empty.bin")
    assert not is_resource_path_ready(tmp_path, "empty-directory")
    assert not is_resource_path_ready(tmp_path, "metadata-only-directory")
    assert is_resource_path_ready(tmp_path, "ready.bin")
    assert is_resource_path_ready(tmp_path, "ready-directory")


def test_model_installer_repair_refills_zero_length_manifest_file(tmp_path, monkeypatch):
    from app.services.model_installer import ModelInstaller

    required_path = "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/s1v3.ckpt"
    target = tmp_path / required_path
    target.parent.mkdir(parents=True)
    target.touch()
    installer = ModelInstaller(tmp_path)
    monkeypatch.setattr(installer, "_ensure_source", lambda source, progress: None)
    monkeypatch.setattr(installer, "_ensure_environment", lambda config, progress: tmp_path / "python")
    monkeypatch.setattr(installer, "_install_dependencies", lambda *args, **kwargs: None)
    calls = []

    def refill(resource, progress):
        calls.append(resource["kind"])
        if resource["kind"] == "hf_files":
            assert any(file["target"] == required_path for file in resource["files"])
            target.write_bytes(b"weights")

    monkeypatch.setattr(installer, "_download_resource", refill)

    installer.run(
        {"id": "gpt_sovits_v2pro", "required_paths": [required_path]},
        "repair",
        lambda progress: None,
    )

    assert "hf_files" in calls
    assert target.read_bytes() == b"weights"


def test_model_install_manifest_pins_huggingface_resources():
    from app.services.model_installer import MODEL_INSTALL_PLANS

    for plan in MODEL_INSTALL_PLANS.values():
        for resource in plan.get("resources", []):
            if resource["kind"].startswith(("hf_", "modelscope_")):
                revision = resource.get("revision")
                assert isinstance(revision, str)
                assert revision
                if resource["kind"].startswith("hf_"):
                    assert len(revision) == 40


def test_management_warmup_endpoint_rejects_unknown_models():
    from app.main import create_app

    client = TestClient(create_app())
    response = client.post("/api/model-services/unknown_model_123/warmup")
    assert response.status_code == 404
    assert "未知模型服务" in response.json()["detail"]


def test_management_warmup_endpoint_triggers_provider_warmup(monkeypatch):
    import httpx
    from unittest.mock import AsyncMock
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    async def mock_ensure_started(model_id):
        return True

    monkeypatch.setattr(app.state.process_manager, "ensure_started", mock_ensure_started)

    class MockResponse:
        status_code = 200

        def json(self):
            return {"status": "ready", "model": "qwen3_asr_0_6b"}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            return MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    response = client.post("/api/model-services/qwen3_asr_0_6b/warmup")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "succeeded"
    assert payload["model_id"] == "qwen3_asr_0_6b"


def test_management_warmup_endpoint_surfaces_provider_errors(monkeypatch):
    import httpx
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    async def mock_ensure_started(model_id):
        return True

    monkeypatch.setattr(app.state.process_manager, "ensure_started", mock_ensure_started)

    class MockResponse:
        status_code = 500

        def json(self):
            return {
                "error": {
                    "code": "WARMUP_FAILED",
                    "message": "The checkpoint architecture is not recognized",
                }
            }

        @property
        def text(self):
            return "warmup failed"

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            return MockResponse()

        async def get(self, url, **kwargs):
            raise AssertionError("provider errors must not fall back to a health-only success")

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    response = client.post("/api/model-services/qwen3_forced_aligner_0_6b/warmup")

    assert response.status_code == 500
    assert "architecture is not recognized" in response.json()["detail"]


def test_management_warmup_endpoint_surfaces_provider_connection_errors(monkeypatch):
    import httpx
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    async def mock_ensure_started(model_id):
        return True

    monkeypatch.setattr(app.state.process_manager, "ensure_started", mock_ensure_started)

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            raise httpx.ReadError("")

        async def get(self, url, **kwargs):
            raise AssertionError("connection errors must not be converted into health-only success")

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    response = client.post("/api/model-services/qwen3_asr_0_6b/warmup")

    assert response.status_code == 502
    assert "ReadError" in response.json()["detail"]


def test_status_marks_venv_without_core_packages_as_incomplete(monkeypatch, tmp_path):
    import app.routers.management as management
    from app.routers.management import MODEL_CATALOG, _detect_model

    monkeypatch.setattr(management, "REPO_ROOT", tmp_path)

    checkpoints = tmp_path / "models/qwen3-tts/checkpoints"
    checkpoints.mkdir(parents=True)
    (checkpoints / "config.json").write_text("{}", encoding="utf-8")
    (checkpoints / "model.safetensors").write_text("weights", encoding="utf-8")
    marker = tmp_path / "runtime/model-install-state/qwen3_tts.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    python_exe = tmp_path / "services/qwen3-tts-service/.venv/Scripts/python.exe"
    python_exe.parent.mkdir(parents=True)
    python_exe.write_bytes(b"python")
    site_packages = tmp_path / "services/qwen3-tts-service/.venv/Lib/site-packages"
    (site_packages / "pip").mkdir(parents=True)
    (site_packages / "setuptools").mkdir()

    model = next(model for model in MODEL_CATALOG if model["id"] == "qwen3_tts")
    detected = _detect_model(model)

    assert detected["status"] == "incomplete"
    assert detected["missing_paths"] == []
    assert detected["missing_dependencies"] == ["uvicorn", "fastapi"]

    (site_packages / "uvicorn").mkdir()
    (site_packages / "fastapi-0.115.0.dist-info").mkdir()
    detected_ready = _detect_model(model)
    assert detected_ready["status"] == "ready"
    assert detected_ready["missing_dependencies"] == []


def test_catalog_reports_incomplete_for_venv_missing_core_packages(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import app.routers.management as management
    from app.main import create_app

    monkeypatch.setattr(management, "REPO_ROOT", tmp_path)

    checkpoints = tmp_path / "models/qwen3-tts/checkpoints"
    checkpoints.mkdir(parents=True)
    (checkpoints / "config.json").write_text("{}", encoding="utf-8")
    (checkpoints / "model.safetensors").write_text("weights", encoding="utf-8")
    marker = tmp_path / "runtime/model-install-state/qwen3_tts.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    python_exe = tmp_path / "services/qwen3-tts-service/.venv/Scripts/python.exe"
    python_exe.parent.mkdir(parents=True)
    python_exe.write_bytes(b"python")
    site_packages = tmp_path / "services/qwen3-tts-service/.venv/Lib/site-packages"
    (site_packages / "pip").mkdir(parents=True)
    (site_packages / "setuptools").mkdir()

    response = TestClient(create_app()).get("/api/model-services/catalog")

    assert response.status_code == 200
    qwen = next(model for model in response.json()["models"] if model["id"] == "qwen3_tts")
    assert qwen["status"] == "incomplete"
    assert qwen["missing_dependencies"] == ["uvicorn", "fastapi"]
