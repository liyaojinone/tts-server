from types import SimpleNamespace

from fastapi.testclient import TestClient


def _build_client(*, design_enabled: bool = True, capture: dict | None = None):
    """用桩 registry 替换真实供应商，避免测试依赖模型服务进程。"""
    from app.dependencies import get_provider_registry
    from app.main import create_app

    class StubAdapter:
        async def design(self, provider, **kwargs):
            if capture is not None:
                capture.update(kwargs)
            return {
                "voice_id": "designed_test",
                "name": kwargs["name"],
                "status": "ready",
                "metadata": {"instruction": kwargs["instruction"]},
            }

    class StubRegistry:
        def get_provider(self, provider_id):
            return SimpleNamespace(
                provider_id=provider_id,
                capabilities=SimpleNamespace(design=design_enabled),
            )

        def get_adapter(self, provider_id):
            return StubAdapter()

    app = create_app()
    app.dependency_overrides[get_provider_registry] = lambda: StubRegistry()
    return TestClient(app)


def test_design_route_proxies_instruction_and_name():
    capture: dict = {}
    client = _build_client(capture=capture)

    response = client.post(
        "/voxcpm2/v1/design",
        json={"name": "温柔旁白", "instruction": "低沉、语速偏慢的中年男声", "language": "zh"},
    )

    assert response.status_code == 200
    assert response.json()["voice_id"] == "designed_test"
    assert capture["name"] == "温柔旁白"
    assert capture["instruction"] == "低沉、语速偏慢的中年男声"
    assert capture["language"] == "zh"


def test_design_route_rejects_provider_without_design_capability():
    client = _build_client(design_enabled=False)

    response = client.post(
        "/f5_tts/v1/design",
        json={"name": "x", "instruction": "任意描述"},
    )

    assert response.status_code == 404


def test_design_route_rejects_blank_instruction():
    client = _build_client()

    response = client.post(
        "/voxcpm2/v1/design",
        json={"name": "空描述", "instruction": "   "},
    )

    assert response.status_code == 400


def test_only_voxcpm_declares_design_capability():
    from app.main import create_app

    client = TestClient(create_app())
    models = client.get("/v1/models").json()["models"]

    by_id = {model["id"]: model for model in models}
    assert by_id["voxcpm2"]["capabilities"]["design"] is True
    for model_id in ("index_tts_2", "cosyvoice2", "f5_tts", "gpt_sovits_v2pro"):
        assert by_id[model_id]["capabilities"].get("design") is False
