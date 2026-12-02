"""访问本机 Provider 的 HTTP 客户端。

Provider 一律监听本机回环地址（127.0.0.1），请求不应经过系统代理。
更重要的是：httpx 在 trust_env=True 时会解析 NO_PROXY 环境变量，
其中带方括号的 IPv6 字面量（例如代理软件写入的 `[::1]`）会被当成
“主机:端口”而抛 `InvalidURL: Invalid port: ':1]'`，导致 warmup/权重预取
在部分用户机器上直接失败（R-40）。这里统一关闭 trust_env。
"""

import httpx

DEFAULT_WARMUP_TIMEOUT_SECONDS = 600.0


def local_provider_client(
    timeout: float | httpx.Timeout | None = DEFAULT_WARMUP_TIMEOUT_SECONDS,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """创建访问本机 Provider 的 httpx 客户端（不读代理环境）。

    timeout 既可以传秒数（所有阶段共用），也可以传 httpx.Timeout 细分
    连接/读取/写入阶段——权重预取这类“没有总量、可能下载很久”的请求
    需要把读取阶段设为无限，只靠调用方自己的停滞检测兜底。
    """

    return httpx.AsyncClient(timeout=timeout, trust_env=False, transport=transport)


async def warmup_provider(
    base_url: str,
    timeout: float | httpx.Timeout | None = DEFAULT_WARMUP_TIMEOUT_SECONDS,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.Response:
    """向本机 Provider 发送 /v1/warmup 请求。"""

    async with local_provider_client(timeout, transport=transport) as client:
        return await client.post(f"{base_url.rstrip('/')}/v1/warmup")
