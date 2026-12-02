"""代理环境处理：镜像站点必须直连，不能走本机代理。

2026-11 起 hf-mirror.com 会按来源 IP 分流：国内直连返回它自己的
`/api/resolve-cache/...`（真正的镜像内容），而经代理（境外出口）访问时它会
308 跳回 huggingface.co。huggingface_hub 的 HEAD 请求不跟随这种跳转，会抛
"Distant resource does not seem to be on huggingface.co"，进而变成
LocalEntryNotFoundError——Provider 内的权重下载必然失败（R-42）。

因此把镜像主机名写进 NO_PROXY，让镜像流量绕过本机代理：
Provider 进程内的 requests / huggingface_hub / httpx 都会读取该变量。
"""

from __future__ import annotations

import os
from collections.abc import Iterable, MutableMapping
from urllib.parse import urlparse


def _hostname(value: str | None) -> str | None:
    """从配置值里取出主机名，允许省略 scheme（例如 www.modelscope.cn）。"""

    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if "//" not in text:
        text = f"//{text}"
    try:
        host = urlparse(text).hostname
    except ValueError:
        return None
    return host or None


def url_hostnames(*values: str | None) -> list[str]:
    """从若干个地址中提取主机名（去重保序），允许省略 scheme。"""

    hosts: list[str] = []
    for value in values:
        host = _hostname(value)
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def mirror_hostnames(
    hf_endpoint: str | None,
    modelscope_domain: str | None,
) -> list[str]:
    """提取需要直连的镜像主机名（去重保序）。"""

    return url_hostnames(hf_endpoint, modelscope_domain)


def add_no_proxy_hosts(
    env: MutableMapping[str, str],
    hosts: Iterable[str],
) -> None:
    """把主机名并入 NO_PROXY / no_proxy（两种大小写都写，兼容不同客户端）。"""

    wanted = [host for host in hosts if host]
    if not wanted:
        return
    # 两个大小写变量先合并成一份再统一写回，避免只更新其中一个导致条目丢失
    merged: list[str] = []
    for key in ("NO_PROXY", "no_proxy"):
        for part in env.get(key, "").split(","):
            item = part.strip()
            if item and item not in merged:
                merged.append(item)
    for host in wanted:
        if host not in merged:
            merged.append(host)
    if not merged:
        return
    value = ",".join(merged)
    env["NO_PROXY"] = value
    env["no_proxy"] = value


def apply_mirror_no_proxy(
    hf_endpoint: str | None = None,
    modelscope_domain: str | None = None,
    env: MutableMapping[str, str] | None = None,
) -> list[str]:
    """按镜像配置给目标环境补上 NO_PROXY 直连名单，返回新增的主机名。"""

    target = os.environ if env is None else env
    hosts = mirror_hostnames(
        hf_endpoint if hf_endpoint is not None else target.get("HF_ENDPOINT"),
        modelscope_domain
        if modelscope_domain is not None
        else target.get("MODELSCOPE_DOMAIN"),
    )
    add_no_proxy_hosts(target, hosts)
    return hosts
