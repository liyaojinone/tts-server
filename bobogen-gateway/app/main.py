import asyncio
import atexit
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.config import REPO_ROOT
from app.routers.clone import router as clone_router
from app.routers.design import router as design_router
from app.routers.generate import router as generate_router
from app.routers.health import router as health_router
from app.routers.jobs import router as jobs_router
from app.routers.management import MODEL_CATALOG, INSTALLER_LOG, router as management_router
from app.routers.providers import router as providers_router
from app.routers.synthesize import router as synthesize_router
from app.services.process_manager import ProcessManager
from app.services.job_store import GatewayJobStore
from app.services.model_installer import ModelInstallManager
from app.services.huggingface_token import HuggingFaceTokenStore
from app.services.model_source import ModelSourceConfigStore
from app.services.provider_registry import ProviderRegistry
from app.services.provider_http import warmup_provider
from app.services.proxy_env import apply_mirror_no_proxy

# 权重预取只等 provider 自己把权重下载完：跨境链路慢时一小时以上是常态，
# 因此读超时不做上限（由安装器的停滞检测兜底），只限制连接/写入阶段。
PREFETCH_WARMUP_TIMEOUT = httpx.Timeout(connect=30.0, read=None, write=60.0, pool=60.0)

try:
    from app.routers.mcp import init as init_mcp, mcp as mcp_server
except ModuleNotFoundError as exc:
    if exc.name != "mcp":
        raise
    init_mcp = None
    mcp_server = None


def create_app() -> FastAPI:
    tags_metadata = [
        {"name": "00 Health", "description": "Gateway 健康检查和日志查看。"},
        {"name": "01 Models", "description": "统一生成模型发现、能力和动态参数 schema。"},
        {"name": "02 Generate 新统一接口", "description": "推荐使用的新统一音频生成接口。"},
        {"name": "03 Provider 管理", "description": "Provider 列表、状态、生命周期和日志。"},
        {"name": "04 Legacy Provider 旧接口", "description": "兼容旧客户端的 provider 直连风格接口。"},
        {"name": "05 Stable Audio 3 调参", "description": "Stable Audio 3 参数可通过模型详情和统一生成示例查看。"},
        {"name": "06 模型服务管理", "description": "查看本地模型目录、资源检测和服务控制台。"},
    ]
    app = FastAPI(
        title="BoboGen Gateway",
        version="0.1.0",
        description="BoboGen Server 统一生成网关。Postman/Apifox 可直接导入 `/openapi.json`。",
        openapi_tags=tags_metadata,
    )
    registry = ProviderRegistry.from_directory()
    source_config_store = ModelSourceConfigStore(REPO_ROOT / "runtime" / "model-source-config.json")
    # 镜像站点必须直连：经代理访问 hf-mirror 会被 308 跳回官方，Provider 内下载必失败。
    # 只有确实存在镜像端点（modelscope_enabled 打开）时才处理；只开 pip 镜像时无需干预。
    initial_source_config = source_config_store.get()
    if initial_source_config.has_mirror_endpoints:
        apply_mirror_no_proxy(
            initial_source_config.hf_endpoint,
            initial_source_config.modelscope_domain,
        )
    huggingface_token_store = HuggingFaceTokenStore(
        REPO_ROOT / "runtime" / "secrets" / "huggingface-token.bin"
    )
    manager = ProcessManager(
        registry.provider_map,
        source_config_store=source_config_store,
        huggingface_token_store=huggingface_token_store,
    )
    app.state.provider_registry = registry
    app.state.process_manager = manager
    app.state.model_source_config_store = source_config_store
    app.state.huggingface_token_store = huggingface_token_store
    app.state.job_store = GatewayJobStore()
    async def prefetch_model_weights(model_id: str) -> None:
        """让引擎的官方运行时真正下载/加载权重（upstream_managed 模型）。"""
        provider = registry.get_provider_by_model(model_id)
        try:
            await manager.ensure_started(provider.provider_id)
            base_url = provider.network.base_url.rstrip("/")
            # 本机 Provider 通信不读代理环境（NO_PROXY 里的 [::1] 会让 httpx 抛 InvalidURL，R-40）
            # 不用固定总超时：权重下载可能持续数小时，改由安装器按“体积是否还在增长”判停滞。
            try:
                response = await warmup_provider(base_url, timeout=PREFETCH_WARMUP_TIMEOUT)
            except httpx.TimeoutException as exc:
                raise RuntimeError(
                    "权重预取失败：等待本机模型服务下载权重超时。请检查网络后重试，已下载的部分会续传。"
                ) from exc
            except httpx.TransportError as exc:
                raise RuntimeError(
                    f"权重预取失败：无法连接本机模型服务（{type(exc).__name__}）。请稍后重试。"
                ) from exc
            if response.status_code == 404:
                # 引擎未实现 warmup，权重仍会在首次实际使用时由官方机制加载。
                return
            if response.status_code >= 400:
                raise RuntimeError(
                    f"权重预取失败: HTTP {response.status_code} {response.text[:200]}"
                )
        except asyncio.CancelledError:
            # 用户取消安装：连同官方运行时下载进程一起停掉，避免后台继续占带宽。
            try:
                await manager.stop(provider.provider_id)
            except Exception:  # noqa: BLE001 - 取消路径不能再抛出其他错误
                pass
            raise

    install_manager = ModelInstallManager(
        REPO_ROOT,
        MODEL_CATALOG,
        log_path=INSTALLER_LOG,
        source_config_store=source_config_store,
        huggingface_token_store=huggingface_token_store,
        prefetch=prefetch_model_weights,
    )
    app.state.model_install_manager = install_manager

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            # 网关退出时终止所有仍在运行的下载/安装子进程树，避免重启后
            # 残留孤儿进程占着模型缓存 .lock 文件。
            install_manager.shutdown()

    # 兜底：进程未走 ASGI lifespan（如直接退出/异常结束）时也执行清理。
    atexit.register(install_manager.shutdown)

    app.include_router(clone_router)
    app.include_router(design_router)
    app.include_router(generate_router)
    app.include_router(health_router)
    app.include_router(jobs_router)
    app.include_router(management_router)
    app.include_router(providers_router)
    app.include_router(synthesize_router)

    if init_mcp is not None and mcp_server is not None:
        init_mcp(registry, manager)
        app.mount("/mcp", mcp_server.sse_app())

    # 必须在所有 include_router/mount 之后设置：FastAPI 的 include_router 会
    # 把子路由 lifespan 与当前值合并，提前设置会被默认 lifespan 再包一层。
    app.router.lifespan_context = lifespan
    return app