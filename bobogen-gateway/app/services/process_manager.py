import asyncio
import os
import signal
import subprocess
from datetime import datetime
from pathlib import Path

import httpx

from app.core.exceptions import (
    ProviderDisabledError,
    ProviderExternalStartRequiredError,
    ProviderNotFoundError,
    ProviderStartTimeoutError,
)
from app.core.state import ProviderRuntimeState
from app.services.model_source import ModelSourceConfigStore
from app.services.proxy_env import add_no_proxy_hosts, mirror_hostnames
from app.services.huggingface_token import HuggingFaceTokenStore, requires_huggingface_token

LOG_DIR = Path("logs")


def _sanitize_no_proxy(value: str) -> str:
    """移除 NO_PROXY 中 httpx 无法解析的 IPv6 字面量条目。

    部分代理软件（Clash、v2ray 等）会把 [::1] 写进 NO_PROXY。
    httpx 0.28 构造客户端时会用 URLPattern 解析每个条目，把 [::1]
    当成“主机:端口”，抛 InvalidURL（Invalid port: ':1]'）。
    上游 SDK（例如 huggingface_hub）在 Provider 进程内创建 httpx 客户端
    时同样读这个变量，于是 warmup/权重下载直接失败（R-40）。
    """

    entries = [item.strip() for item in value.split(",")]
    kept = [item for item in entries if item and "[" not in item and "]" not in item]
    return ",".join(kept)


def _sanitize_proxy_environment(env: dict[str, str]) -> None:
    """清洗传给 Provider 子进程的代理环境变量（原地修改）。"""

    for key in ("NO_PROXY", "no_proxy"):
        value = env.get(key)
        if value:
            env[key] = _sanitize_no_proxy(value)


class ProcessManager:
    def __init__(
        self,
        providers: dict,
        source_config_store: ModelSourceConfigStore | None = None,
        huggingface_token_store: HuggingFaceTokenStore | None = None,
    ):
        self.providers = providers
        self.source_config_store = source_config_store
        self.huggingface_token_store = huggingface_token_store
        self._states: dict[str, ProviderRuntimeState] = {}
        self._processes: dict[str, subprocess.Popen] = {}
        self._locks = {provider_id: asyncio.Lock() for provider_id in providers}

    def get_state(self, provider_id: str) -> ProviderRuntimeState:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ProviderNotFoundError(f"Provider not found: {provider_id}", {"provider_id": provider_id})
        if provider_id not in self._states:
            self._states[provider_id] = ProviderRuntimeState(
                provider_id=provider_id,
                status="stopped",
                port=provider.network.port,
            )
        return self._states[provider_id]

    def list_states(self) -> list[ProviderRuntimeState]:
        return [self.get_state(provider_id) for provider_id in self.providers]

    async def refresh_state(self, provider_id: str) -> ProviderRuntimeState:
        state = self.get_state(provider_id)
        if await self._is_healthy(provider_id):
            # 引擎只要存活就恢复为 healthy，避免一次探活抖动后永久停在 stopped
            state.status = "healthy"
            state.last_health_at = datetime.now()
            return state
        if state.status == "healthy":
            state.status = "stopped"
            state.pid = None
            state.last_error = "healthcheck failed"
        return state

    async def list_states_refreshed(self) -> list[ProviderRuntimeState]:
        # 并发探活：未运行 Provider 的 TCP 连接在部分 Windows 环境会被防火墙拖到约 2s 才失败，
        # 串行遍历 13 个 Provider 会让 /v1/providers/status 卡住 25s+（客户端停止服务因此假死）。
        provider_ids = list(self.providers)
        await asyncio.gather(
            *(self.refresh_state(provider_id) for provider_id in provider_ids),
            return_exceptions=True,
        )
        return [self.get_state(provider_id) for provider_id in provider_ids]

    async def ensure_started(self, provider_id: str) -> ProviderRuntimeState:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ProviderNotFoundError(f"Provider not found: {provider_id}", {"provider_id": provider_id})
        if not provider.enabled:
            raise ProviderDisabledError(f"Provider disabled: {provider_id}", {"provider_id": provider_id})
        async with self._locks[provider_id]:
            state = self.get_state(provider_id)
            if state.status == "healthy":
                if await self._is_healthy(provider_id):
                    state.last_health_at = datetime.now()
                    state.last_used_at = datetime.now()
                    return state
                state.status = "stopped"
                state.pid = None
                state.last_error = "healthcheck failed"
            # 先检查服务是否已被手动启动（如 Linux 上手动 start.sh）
            if await self._is_healthy(provider_id):
                state.status = "healthy"
                state.last_health_at = datetime.now()
                state.last_used_at = datetime.now()
                return state
            if provider.runtime.launch_mode == "external":
                return await self._require_external_start(provider_id)
            return await self._start_locked(provider)

    async def start(self, provider_id: str) -> ProviderRuntimeState:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ProviderNotFoundError(f"Provider not found: {provider_id}", {"provider_id": provider_id})
        if provider.runtime.launch_mode == "external":
            return await self._require_external_start(provider_id)
        async with self._locks[provider_id]:
            return await self._start_locked(provider)

    async def _start_locked(self, provider) -> ProviderRuntimeState:
        """启动 provider；调用方必须已持有该 provider 的锁。

        幂等：已有本次启动且健康的进程就复用；端口已有健康进程就采用；
        进程异常退出立即失败，避免“启动中”长时间卡住。
        """
        provider_id = provider.provider_id
        state = self.get_state(provider_id)
        process = self._processes.get(provider_id)

        if process is not None:
            if process.poll() is None:
                if await self._wait_until_healthy(provider_id, process):
                    return self._mark_healthy(state, process.pid)
                self._terminate_process(provider_id)
                state.status = "failed"
                state.last_error = "healthcheck timeout"
                raise ProviderStartTimeoutError(
                    f"Provider {provider_id} failed to become healthy within "
                    f"{provider.runtime.startup_timeout_ms} ms",
                    {"provider_id": provider_id},
                )
            self._processes.pop(provider_id, None)

        # 端口已有健康进程（外部/手动启动）：直接采用，不重复启动
        if await self._is_healthy(provider_id):
            return self._mark_healthy(state, None)

        # 单卡显存互斥保护（默认开启，可用 BOBOGEN_EXCLUSIVE_GPU=0 关闭）：
        # 启动新模型子进程前先停掉其他托管中的模型进程，释放显存并支持 TTS/SFX/Music 全自动无缝切换
        await self._release_other_providers(provider_id)

        state.status = "starting"
        state.startup_attempts += 1
        state.pid = await self._launch_process(provider)
        state.started_at = datetime.now()
        spawned = self._processes.get(provider_id)
        if not await self._wait_until_healthy(provider_id, spawned):
            self._terminate_process(provider_id)
            state.status = "failed"
            state.last_error = "healthcheck timeout"
            raise ProviderStartTimeoutError(
                f"Provider {provider_id} failed to become healthy within "
                f"{provider.runtime.startup_timeout_ms} ms",
                {"provider_id": provider_id},
            )
        state.last_health_at = datetime.now()
        state.last_used_at = datetime.now()
        return self._mark_healthy(state, state.pid)

    def _mark_healthy(self, state: ProviderRuntimeState, pid: int | None) -> ProviderRuntimeState:
        state.status = "healthy"
        state.pid = pid
        state.last_health_at = datetime.now()
        state.last_used_at = datetime.now()
        return state

    async def _release_other_providers(self, target_provider_id: str) -> None:
        flag = os.environ.get("BOBOGEN_EXCLUSIVE_GPU", "1").strip().lower()
        if flag in ("0", "false", "no", "off"):
            return
        stopped_any = False
        for other_id, provider in self.providers.items():
            if other_id == target_provider_id:
                continue
            state = self.get_state(other_id)
            pid = state.pid
            if pid is None:
                # 网关重启或外部启动后，状态会被探活恢复为 healthy 但 pid 为空；
                # 只按 self._processes 清理会漏掉这些孤儿进程，导致新模型启动时显存不足。
                pid = self._find_listening_pid(provider.network.port)
            if pid is None:
                if state.status in ("healthy", "running", "starting"):
                    state.status = "stopped"
                    state.pid = None
                continue
            self._terminate_pid(pid)
            self._processes.pop(other_id, None)
            state.status = "stopped"
            state.pid = None
            stopped_any = True
        if stopped_any:
            await asyncio.sleep(0.5)

    def _find_listening_pid(self, port: int) -> int | None:
        """按端口查找监听进程，用于清理网关未跟踪的孤儿模型服务。"""

        if not port:
            return None
        if os.name == "nt":
            try:
                result = subprocess.run(
                    ["netstat", "-ano", "-p", "tcp"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) < 5 or parts[0].upper() != "TCP":
                    continue
                if not parts[1].endswith(f":{port}") or parts[3].upper() != "LISTENING":
                    continue
                try:
                    return int(parts[4])
                except ValueError:
                    return None
            return None
        try:
            result = subprocess.run(
                ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        for line in result.stdout.splitlines():
            try:
                return int(line.strip())
            except ValueError:
                continue
        return None

    def _terminate_pid(self, pid: int) -> None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                check=False,
                capture_output=True,
            )
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return

    def _terminate_process(self, provider_id: str) -> None:
        process = self._processes.pop(provider_id, None)
        if process is None or process.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                check=False,
                capture_output=True,
            )
        else:
            process.terminate()

    async def stop(self, provider_id: str) -> None:
        tracked = provider_id in self._processes
        self._terminate_process(provider_id)
        state = self.get_state(provider_id)
        if not tracked:
            pid = state.pid or self._find_listening_pid(state.port)
            if pid is not None:
                self._terminate_pid(pid)
        state.status = "stopped"
        state.pid = None

    async def restart(self, provider_id: str) -> ProviderRuntimeState:
        await self.stop(provider_id)
        return await self.start(provider_id)

    async def healthcheck(self, provider_id: str) -> bool:
        provider = self.providers[provider_id]
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.get(f"{provider.network.base_url}{provider.network.healthcheck_path}")
            return response.status_code == 200

    async def _is_healthy(self, provider_id: str) -> bool:
        try:
            return await self.healthcheck(provider_id)
        except Exception:
            return False

    def get_logs(self, provider_id: str, stream: str = "combined", lines: int = 100) -> str:
        log_dir = LOG_DIR / provider_id
        log_file = log_dir / "combined.log"
        if not log_file.exists():
            log_file = log_dir / f"{stream}.log"
        if not log_file.exists():
            return ""
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
        return "".join(all_lines[-lines:])

    async def _wait_until_healthy(
        self,
        provider_id: str,
        process: subprocess.Popen | None = None,
    ) -> bool:
        provider = self.providers[provider_id]
        timeout_seconds = provider.runtime.startup_timeout_ms / 1000
        deadline = asyncio.get_event_loop().time() + timeout_seconds
        while asyncio.get_event_loop().time() < deadline:
            # 刚拉起的进程若已退出（例如端口被占用），立即失败，不空等超时
            if process is not None and process.poll() is not None:
                return False
            try:
                if await self.healthcheck(provider_id):
                    return True
            except Exception:
                pass
            await asyncio.sleep(0.1)
        return False

    async def _require_external_start(self, provider_id: str) -> ProviderRuntimeState:
        provider = self.providers[provider_id]
        state = self.get_state(provider_id)
        state.status = "starting"
        state.startup_attempts += 1
        if await self._is_healthy(provider_id):
            state.status = "healthy"
            state.pid = None
            state.last_health_at = datetime.now()
            state.last_used_at = datetime.now()
            return state

        compose_service = self._compose_service_name(provider_id)
        state.status = "failed"
        state.last_error = "external service is not running"
        raise ProviderExternalStartRequiredError(
            (
                f"Provider {provider_id} is external. Start it with: "
                f"bash start.sh --docker --model {compose_service} "
                f"or docker compose --profile {compose_service} up -d {compose_service}"
            ),
            {
                "provider_id": provider_id,
                "compose_service": compose_service,
                "start_command": f"bash start.sh --docker --model {compose_service}",
            },
        )

    def _compose_service_name(self, provider_id: str) -> str:
        if provider_id == "stable_audio_3_small_sfx":
            return "stable-audio3"
        return provider_id.replace("_", "-")

    async def _launch_process(self, provider) -> int:
        env = os.environ.copy()
        _sanitize_proxy_environment(env)
        env.update(provider.runtime.env)
        if self.source_config_store is not None:
            model_id = provider.model_id or provider.provider_id
            env.update(self.source_config_store.get().env_for(model_id))
        # 镜像域名必须直连：Provider 内的 huggingface_hub/requests 读 NO_PROXY
        add_no_proxy_hosts(
            env,
            mirror_hostnames(env.get("HF_ENDPOINT"), env.get("MODELSCOPE_DOMAIN")),
        )
        model_id = provider.model_id or provider.provider_id
        if self.huggingface_token_store is not None and requires_huggingface_token(model_id):
            token = self.huggingface_token_store.get()
            if token:
                # 受限（gated）模型在运行期访问权重仓库时需要凭据；
                # HF_TOKEN 是新版 huggingface_hub 的变量名，旧版读 HUGGINGFACE_HUB_TOKEN
                env["HF_TOKEN"] = token
                env["HUGGINGFACE_HUB_TOKEN"] = token
        log_dir = LOG_DIR / provider.provider_id
        log_dir.mkdir(parents=True, exist_ok=True)
        combined_f = (log_dir / "combined.log").open("a", encoding="utf-8", errors="replace")
        combined_f.write(f"\n--- started at {datetime.now().isoformat()} ---\n")
        combined_f.flush()
        process = subprocess.Popen(
            provider.runtime.command,
            cwd=provider.runtime.cwd,
            env=env,
            stdout=combined_f,
            stderr=subprocess.STDOUT,
        )
        self._processes[provider.provider_id] = process
        return process.pid