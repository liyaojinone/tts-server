import asyncio

import httpx

from app.services.provider_http import local_provider_client, warmup_provider


def test_warmup_provider_ignores_ipv6_no_proxy(monkeypatch):
    """R-40：NO_PROXY 含 [::1] 时，httpx 默认客户端会在构造阶段抛 InvalidURL。"""

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"status": "ready"})

    response = asyncio.run(
        warmup_provider("http://127.0.0.1:5115/", transport=httpx.MockTransport(handler))
    )

    assert response.status_code == 200
    assert seen["url"] == "http://127.0.0.1:5115/v1/warmup"


def test_local_provider_client_disables_trust_env():
    """本机 Provider 客户端必须关闭代理环境读取。"""

    client = local_provider_client(5.0)
    try:
        assert client._trust_env is False
    finally:
        asyncio.run(client.aclose())

def test_warmup_provider_accepts_httpx_timeout_object():
    """权重预取需要把读超时设为无限，只靠细分 Timeout 对象表达。"""

    timeout = httpx.Timeout(connect=30.0, read=None, write=60.0, pool=60.0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ready"})

    response = asyncio.run(
        warmup_provider(
            "http://127.0.0.1:5115",
            timeout=timeout,
            transport=httpx.MockTransport(handler),
        )
    )

    assert response.status_code == 200
