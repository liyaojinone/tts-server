"""pip 索引实测：用真实制品的分片下载挑出当下可用的镜像。

为什么需要它：pip 下载单个文件只走一条连接，而各镜像的单连接吞吐差异极大
（实测同一制品在某个源上 56 KB/s、在另一个源上 10 MB/s）。只按固定顺序
硬编码一个源，等于把某次测量的结果当成常量，换个网络或换个镜像就会翻车。

这里的探测刻意贴近 pip 的真实行为：走同样的系统代理环境、请求真实 wheel、
按实际读到的字节数除以耗时算吞吐，而不是只看索引页的响应延迟。
"""

from __future__ import annotations

import concurrent.futures
import re
import time
import urllib.parse
import urllib.request

# 探测用制品：选热门包，各镜像都有缓存，且体积远大于探测窗口。
PROBE_PACKAGE = "numpy"
# 单次探测最多读 4 MB，够区分「几十 KB/s」和「几 MB/s」。
PROBE_BYTES = 4 * 1024 * 1024
# 每个源最多采样 2.5 秒；索引页额外给 5 秒，避免慢站把整体探测拖到十几秒。
PROBE_SECONDS = 2.5
PROBE_TIMEOUT = 5.0

_HREF_PATTERN = re.compile(r'href="([^"#]+)')


def _first_wheel_url(index_url: str) -> str | None:
    """从简单索引页里取第一个 wheel 的绝对地址。"""

    page = index_url.rstrip("/") + f"/{PROBE_PACKAGE}/"
    with urllib.request.urlopen(page, timeout=PROBE_TIMEOUT) as response:
        html = response.read(512 * 1024).decode("utf-8", "replace")
    for href in _HREF_PATTERN.findall(html):
        if href.endswith(".whl"):
            return urllib.parse.urljoin(page, href)
    return None


def probe_index(index_url: str) -> dict[str, object]:
    """测单个索引的可用吞吐，任何异常都收敛成 ok=False。"""

    started = time.monotonic()
    try:
        file_url = _first_wheel_url(index_url)
        if not file_url:
            return {
                "url": index_url,
                "ok": False,
                "error": "索引里没有可用制品",
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        request = urllib.request.Request(
            file_url,
            headers={"Range": f"bytes=0-{PROBE_BYTES - 1}"},
        )
        read = 0
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
            begin = time.monotonic()
            while read < PROBE_BYTES and time.monotonic() - begin < PROBE_SECONDS:
                chunk = response.read(min(262144, PROBE_BYTES - read))
                if not chunk:
                    break
                read += len(chunk)
            elapsed = max(time.monotonic() - begin, 0.001)
        if read == 0:
            return {
                "url": index_url,
                "ok": False,
                "error": "制品没有返回数据",
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        return {
            "url": index_url,
            "ok": True,
            "bytes_per_second": int(read / elapsed),
            "sampled_bytes": read,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - 探测失败不应影响安装流程
        return {
            "url": index_url,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }


def probe_indexes(urls: list[str]) -> list[dict[str, object]]:
    """并发探测多个索引，返回顺序与入参一致。"""

    if not urls:
        return []
    workers = min(len(urls), 6)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(probe_index, urls))


def rank_indexes(results: list[dict[str, object]], fallback: list[str]) -> list[str]:
    """按实测吞吐从高到低排序；不可用的源仍保留在末尾作为兜底。"""

    usable = [
        result
        for result in results
        if result.get("ok") and isinstance(result.get("bytes_per_second"), int)
    ]
    usable.sort(key=lambda item: int(item["bytes_per_second"]), reverse=True)
    ordered = [str(item["url"]) for item in usable]
    for url in fallback:
        if url not in ordered:
            ordered.append(url)
    return ordered
