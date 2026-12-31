"""Model resource installation for the server-side model management page.

The installer deliberately owns a small, versioned allow-list.  It never accepts
URLs or paths from the browser and it never updates an existing upstream checkout.
An installation operation only fills missing resources from the pinned source and
model repositories in this module.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
import inspect
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

from app.services.proxy_env import add_no_proxy_hosts, apply_mirror_no_proxy, url_hostnames
from app.services.model_source import (
    ModelSourceConfig,
    ModelSourceConfigError,
    ModelSourceConfigStore,
    pip_index_candidates,
    pip_index_label,
)
from app.services.pip_probe import probe_indexes, rank_indexes
from app.services.huggingface_token import HuggingFaceTokenStore, requires_huggingface_token


LOGGER = logging.getLogger(__name__)


class ModelInstallError(RuntimeError):
    """Raised when a model's fixed installation plan cannot be completed."""


class _GitCommandTimeoutError(ModelInstallError):
    """git 命令超时；网络重试不会重放超时命令，避免重复等待半小时。"""


@dataclass(frozen=True)
class InstallProgress:
    step: str
    message: str
    # 阶段内进度（0.0–1.0）；阶段本身不可估算时保持 None，客户端不显示百分比
    fraction: float | None = None
    # 传输进度（字节）与实时速度/剩余时间；无法估算时保持 None，客户端按需展示
    transferred_bytes: int | None = None
    total_bytes: int | None = None
    bytes_per_second: float | None = None
    eta_seconds: float | None = None


# 下载速度的采样窗口。太快会跟着瞬时抖动跳变，太慢又对降速不敏感。
_TRANSFER_RATE_WINDOW_SECONDS = 8.0


class _TransferRateMeter:
    """用滑动窗口估算传输速度和剩余时间。

    只保留最近 ``window_seconds`` 内的 (时间, 字节) 采样点，速度取窗口内的
    平均增量，避免把某一瞬间的抖动直接展示给用户；剩余时间由总字节数推算，
    总量未知或速度不为正时返回 None。clock 可注入，便于测试。
    """

    def __init__(
        self,
        window_seconds: float = _TRANSFER_RATE_WINDOW_SECONDS,
        clock: Callable[[], float] | None = None,
    ):
        self._window_seconds = window_seconds
        self._clock = clock or time.monotonic
        self._samples: deque[tuple[float, int]] = deque()

    def sample(
        self, transferred: int, total: int | None = None
    ) -> tuple[float | None, float | None]:
        """记录一次采样，返回 (每秒字节数, 预计剩余秒数)。"""

        now = self._clock()
        self._samples.append((now, int(transferred)))
        cutoff = now - self._window_seconds
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.popleft()
        if len(self._samples) < 2:
            return None, None
        first_at, first_bytes = self._samples[0]
        elapsed = now - first_at
        if elapsed <= 0:
            return None, None
        speed = (int(transferred) - first_bytes) / elapsed
        if speed <= 0:
            return None, None
        speed = round(speed, 1)
        if not total or total <= 0:
            return speed, None
        remaining = max(0, int(total) - int(transferred))
        return speed, round(remaining / speed, 1)


# 资源下载遇到网络抖动（SSL EOF、连接被重置等）时自动重试，
# 避免一次瞬时抖动就让整次安装失败
RESOURCE_DOWNLOAD_ATTEMPTS = 3
RESOURCE_DOWNLOAD_RETRY_DELAY_SECONDS = 3

# 「ModelScope 加速」开关（modelscope_enabled）打开时，对存在等价 ModelScope
# 仓库的资源直接从国内源下载。
# 实测 ModelScope 单连接可达 9.6~10.5 MB/s，而 hf-mirror 只有 0.084 MB/s，
# 差了两个数量级。这里只用标准库 urllib，不引入 modelscope SDK（避免新增依赖，
# 也避免 SDK 自带的缓存布局/断点续传行为变化影响受管目录）。
MODELSCOPE_DEFAULT_HOST = "www.modelscope.cn"
MODELSCOPE_DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB 分块，兼顾进度粒度与吞吐
MODELSCOPE_DOWNLOAD_ATTEMPTS = 3
MODELSCOPE_DOWNLOAD_RETRY_DELAY_SECONDS = 2.0
# UI 状态列里提示回退时使用的固定文案（不暴露英文异常原文）
MODELSCOPE_FALLBACK_MESSAGE = "ModelScope 下载失败，回退 Hugging Face 源"

# 取消安装时等待后台任务收尾的上限。下载/命令子进程会被立即强杀，正常几十毫秒
# 内就会回到 cancelled；超过该上限仍强制把任务标记为终态，避免界面永久卡在
# 「正在停止…」。
INSTALL_CANCEL_SETTLE_TIMEOUT_SECONDS = 1.5


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """强制结束进程及全部子进程。

    Windows 下 ``Popen.terminate()`` 只结束直接子进程，git-remote-https、pip 的
    下载子进程、Python 下载 worker 等会继续存活；必须使用 ``taskkill /T /F``。
    POSIX 下优先按进程组强杀（启动子进程时已使用 ``start_new_session``）。
    """

    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=5,
            )
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except OSError:
            process.kill()
    except Exception:  # noqa: BLE001 - 进程可能刚好退出，回退到直接 kill
        try:
            if process.poll() is None:
                process.kill()
        except OSError:
            pass


class _InstallCancellation:
    """一次安装任务的取消令牌，并登记需要随取消一起强杀的进程树。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._processes: set[subprocess.Popen] = set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float) -> bool:
        """等待若干秒；期间收到取消会立即返回 True。"""

        return self._event.wait(timeout)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            processes = list(self._processes)
        for process in processes:
            _terminate_process_tree(process)

    def register(self, process: subprocess.Popen) -> bool:
        """登记子进程；若取消已发生则立即强杀并返回 False。"""

        with self._lock:
            if self._event.is_set():
                cancelled = True
            else:
                self._processes.add(process)
                cancelled = False
        if cancelled:
            _terminate_process_tree(process)
            return False
        return True

    def unregister(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.discard(process)


# 认证/权限类错误（受限 gated 仓库、无效令牌）重试不会成功。继续重试只会
# 拖延失败时间，还会让用户误以为是网络抖动。命中这些标记时立即失败。
_AUTH_ERROR_MARKERS = (
    "gatedrepoerror",
    "401 client error",
    "403 client error",
    "is restricted",
    "please log in",
)


def _is_authentication_error(exc: BaseException) -> bool:
    """判断异常是否为 Hugging Face 认证/权限类错误（gated 模型、无效 Token）。"""

    parts: list[str] = []
    current: BaseException | None = exc
    seen = 0
    # 顺着异常链（__cause__/__context__）收集类型与文本；限制层数防止环
    while current is not None and seen < 6:
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
        seen += 1
    text = " | ".join(parts).lower()
    return any(marker in text for marker in _AUTH_ERROR_MARKERS)

# 源码克隆：单条 git 命令的超时，以及网络失败后的重试间隔。
# 大型模型仓库（TIGER-DnR 约 70MB）在跨境链路上很容易中途断流，必须给
# clone 一个明确上限，否则安装任务会永久卡住且没有任何反馈。
GIT_COMMAND_TIMEOUT_SECONDS = 1800
GIT_CLONE_RETRY_DELAYS_SECONDS = (5, 15)

# 官方运行时预取权重（upstream_managed）的停滞判定。权重由 provider 进程
# 自己下载，安装器只能旁观目录体积；跨境链路常见“连上了但完全不涨”，
# 必须靠停滞检测把任务判失败，否则任务会一直挂着且用户看不到原因。
PREFETCH_STALL_TIMEOUT_SECONDS = 900.0

# git 的进度行；不同 git 版本可能只给出其中几个字段
_GIT_PROGRESS_PATTERN = re.compile(
    r"^(?P<phase>Enumerating objects|Counting objects|Compressing objects|"
    r"Receiving objects|Resolving deltas|Updating files|Checking out files):\s+"
    r"(?P<percent>\d+)%(?:\s*\((?P<current>\d+)/(?P<total>\d+)\))?"
    r"(?:,\s*(?P<size>[\d.]+\s*[KMGTP]?i?B))?"
    r"(?:\s*\|\s*(?P<speed>[\d.]+\s*[KMGTP]?i?B/s))?"
)

# “Receiving objects” 只占一次传输的一部分工作；把各阶段百分比映射到 0–1
# 的加权区间，避免进度条从 100% 又跳回 0%。
_GIT_PROGRESS_PHASE_RANGES = {
    "Receiving objects": (0.0, 0.9),
    "Resolving deltas": (0.9, 0.99),
    "Updating files": (0.99, 1.0),
    "Checking out files": (0.99, 1.0),
}

# git 进度行里的已传输大小/速度（如 "1.2 MiB"、"800 KiB/s"）换算成字节
_GIT_SIZE_PATTERN = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[KMGTP]?i?B)")
_GIT_SIZE_UNITS = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "PiB": 1024**5,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "PB": 1000**5,
}


def _parse_git_size(text: str | None) -> float | None:
    """把 git 进度行中的大小文本换算成字节数，无法解析时返回 None。"""

    if not text:
        return None
    match = _GIT_SIZE_PATTERN.search(text)
    if match is None:
        return None
    multiplier = _GIT_SIZE_UNITS.get(match.group("unit"))
    if multiplier is None:
        return None
    return float(match.group("value")) * multiplier


def _remove_tree(path: Path) -> None:
    """删除目录，并兼容 Windows 下 .git 内的只读文件。

    shutil.rmtree(ignore_errors=True) 在 Windows 上遇到 .git 里的只读文件会
    留下半删目录；后续重试 git clone 会直接报 "already exists and is not an
    empty directory"，导致一次网络抖动让整次安装永久失败。
    """

    if not path.exists():
        return

    def _retry_writable(func, item, _exc_info) -> None:
        try:
            os.chmod(item, stat.S_IWRITE)
            func(item)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_retry_writable)


def _git_environment() -> dict[str, str]:
    """git 子进程环境：非交互 + 关闭 LFS 过滤。

    随包 Git 运行时不含 git-lfs，而部分上游仓库用 LFS 存放示例音频等文件
    （如 index-tts 的 examples/*.wav）。checkout 时 smudge 过滤器找不到
    git-lfs 会直接失败，整次安装被示例资源阻断。安装器只需要源码与脚本，
    不依赖 LFS 内容，因此统一关闭 LFS 过滤，检出指针文件即可。
    """

    env = os.environ.copy()
    # 禁止 git 在需要凭据时等待终端输入，避免后台任务永久挂起
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    base = int(env.get("GIT_CONFIG_COUNT", "0") or "0")
    extra = (
        ("filter.lfs.process", ""),
        ("filter.lfs.smudge", ""),
        ("filter.lfs.clean", ""),
        ("filter.lfs.required", "false"),
    )
    env["GIT_CONFIG_COUNT"] = str(base + len(extra))
    for offset, (key, value) in enumerate(extra):
        env[f"GIT_CONFIG_KEY_{base + offset}"] = key
        env[f"GIT_CONFIG_VALUE_{base + offset}"] = value
    return env


def _is_pip_install(args: list[str]) -> bool:
    """判断命令是否为 pip install（含 ``-m pip`` 形式）。"""

    lowered = [arg.lower() for arg in args]
    return "pip" in lowered and "install" in lowered


def _stable_audio3_environment() -> dict:
    """Stable Audio 3 三个变体共用的官方仓库与服务环境。"""

    return {
        "venv_dir": "services/stable-audio3-service/.venv",
        "setup_commands": [
            ["{python}", "-m", "pip", "install", "-U", "pip"],
            # 官方仓库固定 torch==2.7.1；这里装 cu128 版本（本地版本号不参与
            # ==2.7.1 的匹配），避免在 Windows 上装到 CPU 版 torch
            [
                "{python}",
                "-m",
                "pip",
                "install",
                "torch==2.7.1",
                "torchaudio==2.7.1",
                "--index-url",
                "https://download.pytorch.org/whl/cu128",
            ],
            # 官方仓库按 pyproject 声明运行期依赖（ui/lora 为可选组，不装）
            ["{python}", "-m", "pip", "install", "-e", "models/stable-audio-3/repo"],
            ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
            ["{python}", "-m", "pip", "install", "-e", "services/stable-audio3-service"],
        ],
    }


_REQUIREMENT_NAME_PATTERN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _canonical_requirement_name(name: str) -> str:
    """按 PEP 503 归一化包名，兼容 torch / Torch / torch_audio 等写法。"""

    return re.sub(r"[-_.]+", "-", name).lower()


def _filter_requirements_text(text: str, excluded: Iterable[str]) -> str:
    """复制上游 requirements 内容，但去掉由安装器单独安装的包。

    CosyVoice 上游 requirements.txt 固定 torch==2.3.1（并通过 cu121 索引安装
    cu121 轮子），而安装器必须先装仓库统一的 cu128 Torch。若不跳过这两行，
    pip 会先下载一遍约 2.4GB 的 cu121 轮子，随后又被 cu128 强制覆盖。
    这里只过滤包声明行，保留索引、注释与其余固定依赖，避免安装内容缺失。
    """

    excluded_names = {_canonical_requirement_name(name) for name in excluded}
    kept: list[str] = []
    for line in text.splitlines():
        match = _REQUIREMENT_NAME_PATTERN.match(line)
        if match and _canonical_requirement_name(match.group(1)) in excluded_names:
            continue
        kept.append(line)
    return "\n".join(kept).rstrip("\n") + "\n"


# Every upstream revision used by the installer is written in this manifest.
# Existing repositories are never pulled or replaced by the page.  A future
# service release changes this manifest explicitly.
MODEL_INSTALL_PLANS: dict[str, dict] = {
    "cosyvoice2": {
        "source": {
            "url": "https://github.com/FunAudioLLM/CosyVoice.git",
            "target": "models/cosyvoice/repo",
            "revision": "074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc",
        },
        "environment": {
            "venv_dir": "services/cosyvoice-service/.venv",
            # 上游 requirements.txt 固定 torch==2.3.1 且声明 cu121 索引；安装器
            # 先装仓库统一的 cu128 Torch，再按这份过滤副本安装其余依赖，避免
            # 同一套约 2.4GB 的 Torch 轮子被下载两次。
            "filtered_requirements": {
                "source": "models/cosyvoice/repo/requirements.txt",
                "target": "runtime/model-install-state/cosyvoice2-requirements.txt",
                "exclude": ("torch", "torchaudio"),
            },
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                # setuptools<81 提供 pkg_resources，供 openai-whisper 的构建使用
                ["{python}", "-m", "pip", "install", "setuptools<81", "wheel"],
                ["{python}", "-m", "pip", "install", "tiktoken"],
                # 先单独装 whisper 并跳过构建隔离，避免官方 requirements 里的
                # openai-whisper 在隔离环境中因缺少 pkg_resources 而构建失败
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "openai-whisper==20231117",
                    "--no-build-isolation",
                    "--no-deps",
                ],
                # 先安装仓库统一的 cu128 Torch。上游 requirements.txt 固定的
                # cu121 torch/torchaudio 由过滤副本跳过，最终版本保持不变。
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "torch==2.11.0+cu128",
                    "torchaudio==2.11.0+cu128",
                    "--index-url",
                    "https://download.pytorch.org/whl/cu128",
                ],
                # requirements 过滤副本：保留除 torch/torchaudio 外的全部固定依赖
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "-r",
                    "runtime/model-install-state/cosyvoice2-requirements.txt",
                ],
                # torchaudio 2.11 delegates audio decoding to TorchCodec.  Pin
                # the bridge to the version verified with the portable cu128
                # Torch runtime instead of relying on a machine-level install.
                ["{python}", "-m", "pip", "install", "torchcodec==0.16.0"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "services/cosyvoice-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/cosyvoice2.json",
        "resources": [
            {
                "kind": "hf_snapshot_local",
                "repo_id": "FunAudioLLM/CosyVoice2-0.5B",
                "revision": "eec1ae6c79877dbd9379285cf8789c9e0879293d",
                "target": "models/cosyvoice/repo/pretrained_models/CosyVoice2-0.5B",
            },
            {
                # TorchCodec loads FFmpeg's shared libraries at runtime; keep
                # the same portable FFmpeg payload used by the other local
                # audio services inside CosyVoice's service environment.
                # 固定到 FFmpeg-Builds/FFmpeg-Builds 长期保留的 monthly
                # autobuild（仓库已从 BtbN 更名，旧 GitHub API asset 已失效）
                "kind": "ffmpeg_shared_zip",
                "url": "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-10-31-12-59/ffmpeg-n8.1.3-27-g8dca1586f4-win64-lgpl-shared-8.1.zip",
                "sha256": "5cef7bc48e513f3cee7c881e8b2999d835541edb1846c3e89443a67f8f8556ab",
                "cache_path": "runtime/model-download-cache/ffmpeg-n8.1-win64-lgpl-shared-20261031.zip",
                "target": "services/cosyvoice-service/.venv/ffmpeg",
                "package_glob": "ffmpeg-*-win64-lgpl-shared-*",
            },
        ],
    },
    "gpt_sovits_v2pro": {
        "source": {
            "url": "https://github.com/RVC-Boss/GPT-SoVITS.git",
            "target": "models/gpt-sovits/repo",
            "revision": "d523079fc05d9a8028d6085bffe4a2757c32abb6",
        },
        "environment": {
            "venv_dir": "services/gptsovits-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                # 先装 opencc 的预编译 wheel，规避官方 requirements 中
                # --no-binary=opencc 在 Windows 上触发源码编译
                ["{python}", "-m", "pip", "install", "opencc"],
                ["{python}", "-m", "pip", "install", "torch", "--index-url", "https://download.pytorch.org/whl/cu128"],
                ["{python}", "-m", "pip", "install", "torchcodec"],
                ["{python}", "-m", "pip", "install", "onnxruntime-gpu"],
                ["{python}", "-m", "pip", "install", "-r", "models/gpt-sovits/repo/extra-req.txt", "--no-deps"],
                ["{python}", "-m", "pip", "install", "-r", "models/gpt-sovits/repo/requirements.txt"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "services/gptsovits-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/gpt_sovits_v2pro.json",
        "resources": [
            {
                "kind": "ffmpeg_shared_zip",
                "url": "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-10-31-12-59/ffmpeg-n8.1.3-27-g8dca1586f4-win64-lgpl-shared-8.1.zip",
                "sha256": "5cef7bc48e513f3cee7c881e8b2999d835541edb1846c3e89443a67f8f8556ab",
                "cache_path": "runtime/model-download-cache/ffmpeg-n8.1-win64-lgpl-shared-20261031.zip",
                "target": "services/gptsovits-service/.venv/ffmpeg",
                "package_glob": "ffmpeg-*-win64-lgpl-shared-*",
            },
            {
                "kind": "url_zip_extract",
                "url": "https://www.modelscope.cn/models/XXXXRT/GPT-SoVITS-Pretrained/resolve/master/nltk_data.zip",
                "cache_path": "runtime/model-download-cache/gpt-sovits-nltk_data.zip",
                "target": "services/gptsovits-service/.venv",
                "marker": "nltk_data/corpora/cmudict.zip",
            },
            {
                "kind": "hf_files",
                "repo_id": "XXXXRT/GPT-SoVITS-Pretrained",
                "revision": "0c47645e02a7bc3688d7b263b0042c81e3cd82cd",
                "files": [
                    {
                        "source": "pretrained_models/s1v3.ckpt",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/s1v3.ckpt",
                    },
                    {
                        "source": "pretrained_models/v2Pro/s2Gv2Pro.pth",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/v2Pro/s2Gv2Pro.pth",
                    },
                    {
                        "source": "pretrained_models/chinese-roberta-wwm-ext-large/config.json",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/chinese-roberta-wwm-ext-large/config.json",
                    },
                    {
                        "source": "pretrained_models/chinese-roberta-wwm-ext-large/pytorch_model.bin",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/chinese-roberta-wwm-ext-large/pytorch_model.bin",
                    },
                    {
                        "source": "pretrained_models/chinese-roberta-wwm-ext-large/tokenizer.json",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/chinese-roberta-wwm-ext-large/tokenizer.json",
                    },
                    {
                        "source": "pretrained_models/chinese-hubert-base/config.json",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/chinese-hubert-base/config.json",
                    },
                    {
                        "source": "pretrained_models/chinese-hubert-base/preprocessor_config.json",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/chinese-hubert-base/preprocessor_config.json",
                    },
                    {
                        "source": "pretrained_models/chinese-hubert-base/pytorch_model.bin",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/chinese-hubert-base/pytorch_model.bin",
                    },
                    {
                        "source": "pretrained_models/sv/pretrained_eres2netv2w24s4ep4.ckpt",
                        "target": "models/gpt-sovits/checkpoints/gpt_sovits_v2pro/sv/pretrained_eres2netv2w24s4ep4.ckpt",
                    },
                    {
                        "source": "pretrained_models/fast_langdetect/lid.176.bin",
                        "target": "models/gpt-sovits/repo/GPT_SoVITS/pretrained_models/fast_langdetect/lid.176.bin",
                    },
                ],
            }
        ],
    },
    "index_tts_2": {
        "source": {
            "url": "https://github.com/index-tts/index-tts.git",
            "target": "models/index-tts/repo",
            "revision": "830f6f8f94a51fea23ab1d639027a86200075a4e",
        },
        "environment": {
            "venv_dir": "services/index-tts-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip", "setuptools", "wheel"],
                # descript-audiotools 构建时需要 cython
                ["{python}", "-m", "pip", "install", "cython==3.0.7"],
                # 官方指定 cu128 上的 torch 2.8.*；先装好，后续 -e 安装不会改回 CPU 版
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "torch==2.8.*",
                    "torchaudio==2.8.*",
                    "--index-url",
                    "https://download.pytorch.org/whl/cu128",
                ],
                # 官方仓库按 pyproject 声明全部运行期依赖（webui/deepspeed 是可选组，不装）
                ["{python}", "-m", "pip", "install", "-e", "models/index-tts/repo"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "services/index-tts-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/index_tts_2.json",
        "resources": [
            {
                "kind": "hf_snapshot_local",
                "repo_id": "IndexTeam/IndexTTS-2",
                "revision": "740dcaff396282ffb241903d150ac011cd4b1ede",
                "target": "models/index-tts/checkpoints",
                # 镜像加速时改从 ModelScope 下同名仓库（实测 5622.69 MiB，与 HF
                # 锁定 commit 的文件清单/体积一致）
                "modelscope": {"repo_id": "IndexTeam/IndexTTS-2", "revision": "master"},
            },
            # 官方运行时 infer_v2 会另外从 Hugging Face 取以下权重；
            # 全部预置到项目内缓存（HF_HOME=models/index-tts/hf-home），
            # 保证整目录拷贝后无需联网、也不再写用户级缓存
            # 运行期 maskgct_utils.build_semantic_model() 会
            # Wav2Vec2BertModel.from_pretrained("facebook/w2v-bert-2.0")，
            # 需要权重本体（model.safetensors 2.32GB）；仓库里另一个
            # conformer_shaw.pt（2.33GB）运行期未使用，不必下载
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "facebook/w2v-bert-2.0",
                "revision": "da985ba0987f70aaeb84a80f2851cfac8c697a7b",
                "cache_dir": "models/index-tts/hf-home/hub",
                "allow_patterns": ["*.json", "model.safetensors"],
                # conformer_shaw.pt 是上游训练产物，Wav2Vec2BertModel/特征提取器
                # 只读 model.safetensors 与 json；忽略全部 .pt/.ckpt/.bin 训练权重。
                "ignore_patterns": ["conformer_shaw.pt", "*.pt", "*.ckpt", "*.bin"],
                # MS 同名仓库实测 4435.73 MiB（含未使用的 conformer_shaw.pt），
                # allow_patterns 同样生效，只取 model.safetensors 与 json
                "modelscope": {"repo_id": "facebook/w2v-bert-2.0", "revision": "master"},
            },
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "amphion/MaskGCT",
                "revision": "265c6cef07625665d0c28d2faafb1415562379dc",
                "cache_dir": "models/index-tts/hf-home/hub",
                "allow_patterns": ["semantic_codec/*"],
                # MS 同名仓库实测 6276.15 MiB，semantic_codec/ 子树一致
                "modelscope": {"repo_id": "amphion/MaskGCT", "revision": "master"},
            },
            # 下面两个仓库在 ModelScope 上没有等价仓库，只能继续走 Hugging Face：
            # - funasr/campplus：MS 的 funasr/campplus、AI-ModelScope/campplus、
            #   AI-ModelScope/funasr_campplus 均 404；iic/speech_campplus_sv_zh-cn_16k-common
            #   是 ModelScope pipeline 布局（多 examples/、requirements.txt），
            #   不是 HF 等价仓库，硬指过去会让运行期 from_pretrained 失败
            # - nvidia/bigvgan_v2_22khz_80band_256x：MS 同名仓库与 AI-ModelScope/
            #   镜像名均 404
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "funasr/campplus",
                "revision": "e4b6ede7ce16997aff4ae69fbca1f0175e2afede",
                "cache_dir": "models/index-tts/hf-home/hub",
            },
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "nvidia/bigvgan_v2_22khz_80band_256x",
                "revision": "633ff708ed5b74903e86ff1298cf4a98e921c513",
                "cache_dir": "models/index-tts/hf-home/hub",
                # 推理只读 bigvgan_generator.pt 与 config.json（indextts/BigVGAN/
                # bigvgan.py:511 硬编码该文件名）；仓库里另外 3.2G 是判别器
                # 优化器等训练产物，不参与推理，没必要下载。
                "allow_patterns": ["config.json", "bigvgan_generator.pt"],
                "ignore_patterns": ["*discriminator*", "*3msteps*", "*.bin", "*.ckpt", "*.safetensors"],
            },
        ],
    },
    "index_tts_2_5": {
        "source": {
            "url": "https://github.com/index-tts/index-tts.git",
            "target": "models/index-tts-2_5/repo",
            "revision": "d9e41aac89fd00b3d71497fddb287b7f24613712",
        },
        "environment": {
            "venv_dir": "services/index-tts-2_5-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip", "setuptools", "wheel"],
                ["{python}", "-m", "pip", "install", "cython==3.0.7"],
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "torch==2.8.*",
                    "torchaudio==2.8.*",
                    "--index-url",
                    "https://download.pytorch.org/whl/cu128",
                ],
                ["{python}", "-m", "pip", "install", "-e", "models/index-tts-2_5/repo"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "services/index-tts-2_5-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/index_tts_2_5.json",
        "resources": [
            {
                "kind": "hf_snapshot_local",
                "repo_id": "IndexTeam/IndexTTS-2.5",
                "revision": "c39ce5ba981572cb187443877ff559dfb246ce63",
                "target": "models/index-tts-2_5/checkpoints",
                # 必须完整下载快照：提示词情绪模式依赖快照内的
                # qwen0.6bemo4-merge/ 权重，不能新增会过滤该目录的 ignore_patterns。
                "modelscope": {"repo_id": "IndexTeam/IndexTTS-2.5", "revision": "master"},
            },
            # IndexTTS-2.5 运行时 infer_v2_5 直接读取 checkpoints/hf_cache 下的本地目录
            {
                "kind": "hf_snapshot_local",
                "repo_id": "facebook/w2v-bert-2.0",
                "revision": "da985ba0987f70aaeb84a80f2851cfac8c697a7b",
                "target": "models/index-tts-2_5/checkpoints/hf_cache/w2v-bert-2.0",
                # IndexTTS-2.5 只用 Wav2Vec2BertModel + 特征提取器读取
                # model.safetensors 与 json/config；上游训练产物 conformer_shaw.pt
                # （2.16 GiB）必须排除，否则进度会卡在 99% 且白耗大量下载时间。
                "allow_patterns": ["*.json", "model.safetensors"],
                "ignore_patterns": ["conformer_shaw.pt", "*.pt", "*.ckpt", "*.bin"],
                "modelscope": {"repo_id": "facebook/w2v-bert-2.0", "revision": "master"},
            },
            {
                "kind": "hf_snapshot_local",
                "repo_id": "funasr/campplus",
                "revision": "e4b6ede7ce16997aff4ae69fbca1f0175e2afede",
                "target": "models/index-tts-2_5/checkpoints/hf_cache",
                "allow_patterns": ["campplus_cn_common.bin"],
            },
            {
                "kind": "hf_snapshot_local",
                "repo_id": "nvidia/bigvgan_v2_22khz_80band_256x",
                "revision": "633ff708ed5b74903e86ff1298cf4a98e921c513",
                "target": "models/index-tts-2_5/checkpoints/hf_cache/bigvgan",
                # 推理只读 config.json + bigvgan_generator.pt；排除判别器/3msteps
                # 等训练产物，避免下载 3GB+ 冗余文件。
                "allow_patterns": ["config.json", "bigvgan_generator.pt"],
                "ignore_patterns": ["*discriminator*", "*3msteps*", "*.bin", "*.ckpt", "*.safetensors"],
            },
        ],
    },
    "qwen3_tts": {
        "environment": {
            "venv_dir": "services/qwen3-tts-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip", "setuptools", "wheel"],
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "torch==2.8.*",
                    "torchaudio==2.8.*",
                    "--index-url",
                    "https://download.pytorch.org/whl/cu128",
                ],
                ["{python}", "-m", "pip", "install", "qwen-tts", "soundfile"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "services/qwen3-tts-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/qwen3_tts.json",
        "resources": [
            {
                "kind": "hf_snapshot_local",
                "repo_id": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
                "revision": "5d83992436eae1d760afd27aff78a71d676296fc",
                "target": "models/qwen3-tts/checkpoints",
            },
        ],
    },
    "zipvoice_distill": {
        "source": {
            "url": "https://github.com/k2-fsa/ZipVoice.git",
            "target": "models/zipvoice/repo",
            "revision": "2f7326fbfe999a3ad179e3f1af82a424d4a62819",
        },
        "environment": {
            "venv_dir": "services/zipvoice-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip", "setuptools", "wheel"],
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "torch==2.8.*",
                    "torchaudio==2.8.*",
                    "--index-url",
                    "https://download.pytorch.org/whl/cu128",
                ],
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "lhotse",
                    "huggingface_hub",
                    "safetensors",
                    "vocos",
                    "pypinyin",
                    "jieba",
                    "piper_phonemize_fix",
                    "cn2an",
                    "inflect",
                    "soundfile",
                    "numpy",
                    "tensorboard",
                    "pydub",
                    "fastapi",
                    "uvicorn",
                    "python-multipart",
                ],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "services/zipvoice-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/zipvoice_distill.json",
        "resources": [
            {
                "kind": "hf_snapshot_local",
                "repo_id": "k2-fsa/ZipVoice",
                "revision": "889dd609a42f0de9cf9aac335eae42677becb1b9",
                "target": "models/zipvoice/checkpoints",
                "allow_patterns": [
                    "zipvoice_distill/model.json",
                    "zipvoice_distill/model.pt",
                    "zipvoice_distill/tokens.txt",
                ],
            },
            {
                "kind": "hf_snapshot_local",
                "repo_id": "charactr/vocos-mel-24khz",
                "revision": "0feb3fdd929bcd6649e0e7c5a688cf7dd012ef21",
                "target": "models/zipvoice/vocos-24khz",
                "allow_patterns": ["config.yaml", "pytorch_model.bin"],
            },
        ],
    },
    "voxcpm2": {
        "source": {
            "url": "https://github.com/OpenBMB/VoxCPM.git",
            "target": "models/voxcpm/repo",
            "revision": "616d3d3e630a9c96c2853250eef91b0f39dcd5fa",
        },
        "environment": {
            "venv_dir": "services/voxcpm-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                ["{python}", "-m", "pip", "install", "torch", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu128"],
                # VoxCPM 推理运行期依赖；不装 gradio/torchcodec/datasets/funasr 等
                # 训练与前端专用包（Windows 易构建失败），本体用 --no-deps 安装
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "transformers",
                    "einops",
                    "inflect",
                    "librosa",
                    "modelscope",
                    "numpy",
                    "pydantic",
                    "regex",
                    "safetensors",
                    "soundfile",
                    "tqdm",
                    "huggingface_hub",
                    "wetext",
                ],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-service-kit"],
                ["{python}", "-m", "pip", "install", "-e", "models/voxcpm/repo", "--no-deps"],
                ["{python}", "-m", "pip", "install", "-e", "services/voxcpm-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/voxcpm2.json",
        "resources": [
            {
                "kind": "hf_snapshot_local",
                "repo_id": "openbmb/VoxCPM2",
                "revision": "e8b928065859f2869644c1e2881cbd21f888c659",
                "target": "models/voxcpm/checkpoints",
                # 镜像加速时从 ModelScope 同名仓库下载；MS master 实测与 HF 锁定
                # commit 的 8 个文件体积完全一致，仅多一个 tokenization_voxcpm2.py
                # （Python 分词扩展，权重加载不读它），按需求仍以 master 为准
                "modelscope": {"repo_id": "openbmb/VoxCPM2", "revision": "master"},
            }
        ],
    },
    "stable_audio_3_small_sfx": {
        "source": {
            "url": "https://github.com/Stability-AI/stable-audio-3.git",
            "target": "models/stable-audio-3/repo",
            "revision": "bccf5b7b75734c95a3049bb43bdbc7b3070a31bc",
        },
        # 权重仓库是 Hugging Face 受限（gated）模型，下载需要客户端保存的 Token
        "environment": _stable_audio3_environment(),
        "installation_marker": "runtime/model-install-state/stable_audio_3_small_sfx.json",
        "resources": [
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "stabilityai/stable-audio-3-small-sfx",
                "revision": "ae12755283df9d62ca39a9b050a39a0b607b8c20",
                "cache_dir": "models/stable-audio-3/hf-home/hub",
                # 该仓库在 HF 是受限（gated）模型，需要用户 Token；ModelScope 上
                # 同名仓库公开可下（实测 resolve/master/model_config.json 与
                # LICENSE.md 均 200，无需任何凭据，体积 3331.74 MiB），所以镜像
                # 加速开启时 gated 限制被这条路径自然绕过，无需 GatedRepo 处理
                "modelscope": {
                    "repo_id": "stabilityai/stable-audio-3-small-sfx",
                    "revision": "master",
                },
            }
        ],
    },
    "stable_audio_3_small_music": {
        "source": {
            "url": "https://github.com/Stability-AI/stable-audio-3.git",
            "target": "models/stable-audio-3/repo",
            "revision": "bccf5b7b75734c95a3049bb43bdbc7b3070a31bc",
        },
        "environment": _stable_audio3_environment(),
        "installation_marker": "runtime/model-install-state/stable_audio_3_small_music.json",
        "resources": [
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "stabilityai/stable-audio-3-small-music",
                "revision": "0fef1392cd842149a2b6d445e181c97608faac06",
                "cache_dir": "models/stable-audio-3/hf-home/hub",
                # 该仓库在 HF 是受限（gated）模型，需要用户 Token；ModelScope 上
                # 同名仓库公开可下（实测 resolve/master/model_config.json 与
                # LICENSE.md 均 200，无需任何凭据，体积 3331.74 MiB），所以镜像
                # 加速开启时 gated 限制被这条路径自然绕过，无需 GatedRepo 处理
                "modelscope": {
                    "repo_id": "stabilityai/stable-audio-3-small-music",
                    "revision": "master",
                },
            }
        ],
    },
    "stable_audio_3_medium": {
        "source": {
            "url": "https://github.com/Stability-AI/stable-audio-3.git",
            "target": "models/stable-audio-3/repo",
            "revision": "bccf5b7b75734c95a3049bb43bdbc7b3070a31bc",
        },
        "environment": _stable_audio3_environment(),
        "installation_marker": "runtime/model-install-state/stable_audio_3_medium.json",
        "resources": [
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "stabilityai/stable-audio-3-medium",
                "revision": "27b5a21b791b1b033d193a9e1e3ce78493f102f9",
                "cache_dir": "models/stable-audio-3/hf-home/hub",
                # 该仓库在 HF 是受限（gated）模型，需要用户 Token；ModelScope 上
                # 同名仓库公开可下（实测 resolve/master/model_config.json 与
                # LICENSE.md 均 200，无需任何凭据，体积 9961.43 MiB），所以镜像
                # 加速开启时 gated 限制被这条路径自然绕过，无需 GatedRepo 处理
                "modelscope": {
                    "repo_id": "stabilityai/stable-audio-3-medium",
                    "revision": "master",
                },
            }
        ],
    },
    "qwen3_asr_0_6b": {
        "source": {
            "url": "https://github.com/QwenLM/Qwen3-ASR.git",
            "target": "models/qwen3-asr/repo",
            "revision": "7c6daf77a2421100f5fb066495372c00129d39ff",
        },
        "environment": {
            "venv_dir": "services/qwen3-asr-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                ["{python}", "-m", "pip", "install", "torch", "torchvision", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu128"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "models/qwen3-asr/repo"],
                ["{python}", "-m", "pip", "install", "-e", "services/qwen3-asr-service"],
            ],
        },
        "runtime": {
            "model_id": "qwen3_asr_0_6b",
            "hf_repo_id": "Qwen/Qwen3-ASR-0.6B",
            "cwd": "models/qwen3-asr/repo",
            "entrypoint": "services/qwen3-asr-service/start.ps1",
        },
        "installation_marker": "runtime/model-install-state/qwen3_asr_0_6b.json",
        # 权重原本由 provider 首次加载时才按需下载（走 HF，国内极慢）。这里预置到
        # provider 运行期使用的 HF 缓存（start.ps1 的 HF_HUB_CACHE 就是
        # models/qwen3-asr/hf-home/hub），运行期零改动即可离线命中；三条模型共用
        # 同一个 hub 目录，但落在各自 models--<owner>--<name> 子树下，互不冲突。
        "resources": [
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "Qwen/Qwen3-ASR-0.6B",
                "revision": "5eb144179a02acc5e5ba31e748d22b0cf3e303b0",
                "cache_dir": "models/qwen3-asr/hf-home/hub",
                # MS 同名仓库实测 1793.50 MiB，与 HF 锁定 commit 的文件清单一致
            }
        ],
    },
    "qwen3_asr_1_7b": {
        "source": {
            "url": "https://github.com/QwenLM/Qwen3-ASR.git",
            "target": "models/qwen3-asr/repo",
            "revision": "7c6daf77a2421100f5fb066495372c00129d39ff",
        },
        "environment": {
            "venv_dir": "services/qwen3-asr-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                ["{python}", "-m", "pip", "install", "torch", "torchvision", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu128"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "models/qwen3-asr/repo"],
                ["{python}", "-m", "pip", "install", "-e", "services/qwen3-asr-service"],
            ],
        },
        "runtime": {
            "model_id": "qwen3_asr_1_7b",
            "hf_repo_id": "Qwen/Qwen3-ASR-1.7B",
            "cwd": "models/qwen3-asr/repo",
            "entrypoint": "services/qwen3-asr-service/start.ps1",
        },
        "installation_marker": "runtime/model-install-state/qwen3_asr_1_7b.json",
        # 权重原本由 provider 首次加载时才按需下载（走 HF，国内极慢）。这里预置到
        # provider 运行期使用的 HF 缓存（start.ps1 的 HF_HUB_CACHE 就是
        # models/qwen3-asr/hf-home/hub），运行期零改动即可离线命中；三条模型共用
        # 同一个 hub 目录，但落在各自 models--<owner>--<name> 子树下，互不冲突。
        "resources": [
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "Qwen/Qwen3-ASR-1.7B",
                "revision": "7278e1e70fe206f11671096ffdd38061171dd6e5",
                "cache_dir": "models/qwen3-asr/hf-home/hub",
                # MS 同名仓库实测 4485.24 MiB，与 HF 锁定 commit 的文件清单一致
            }
        ],
    },
    "qwen3_forced_aligner_0_6b": {
        "source": {
            "url": "https://github.com/QwenLM/Qwen3-ASR.git",
            "target": "models/qwen3-asr/repo",
            "revision": "7c6daf77a2421100f5fb066495372c00129d39ff",
        },
        "environment": {
            "venv_dir": "services/qwen3-asr-service/.venv-aligner",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                ["{python}", "-m", "pip", "install", "torch", "torchvision", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu128"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "models/qwen3-asr/repo", "--no-deps"],
                ["{python}", "-m", "pip", "install", "-e", "services/qwen3-asr-service"],
                ["{python}", "-m", "pip", "install", "accelerate", "librosa", "soundfile", "nagisa", "soynlp"],
                # 钉稳定版而不是 git+main：git+GitHub 在弱网下会把整个安装卡死（实测卡 10 分钟以上），
                # 且无法走 pip 镜像；transformers 5.22.2 已包含 Qwen3ASRForTokenClassification（aligner 必需）。
                ["{python}", "-m", "pip", "install", "transformers==5.22.2"],
            ],
        },
        "runtime": {
            "model_id": "qwen3_forced_aligner_0_6b",
            "hf_repo_id": "Qwen/Qwen3-ForcedAligner-0.6B-hf",
            "cwd": "models/qwen3-asr/repo",
            "entrypoint": "services/qwen3-asr-service/start.ps1",
        },
        "installation_marker": "runtime/model-install-state/qwen3_forced_aligner_0_6b.json",
        # 权重预置到 provider 运行期使用的 HF 缓存（HF_HUB_CACHE 同 ASR）。
        # 关于 aligner 的 ModelScope 仓库核查（重要）：
        # - MS 的 Qwen/Qwen3-ForcedAligner-0.6B 不是 HF 格式：config.json 的
        #   model_type="qwen3_asr"、architectures=["Qwen3ASRForConditionalGeneration"]，
        #   缺 processor_config.json 与 tokenizer.json（只有 preprocessor_config.json/
        #   vocab.json/merges.txt）。而运行期用 AutoProcessor +
        #   AutoModelForTokenClassification.from_pretrained，硬指过去会直接失败，
        #   所以这条仓库不能映射。
        # - MS 上另有 Qwen/Qwen3-ForcedAligner-0.6B-hf，文件清单与 HF 的 -hf 仓库
        #   完全一致（含 processor_config.json、tokenizer.json、chat_template.jinja，
        #   architectures=Qwen3ASRForTokenClassification，model.safetensors
        #   1835545960 字节），因此映射到该 -hf 仓库。
        "resources": [
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "Qwen/Qwen3-ForcedAligner-0.6B-hf",
                "revision": "c07281df297b9905d24a508279258cccf987a064",
                "cache_dir": "models/qwen3-asr/hf-home/hub",
            }
        ],
    },
    "campplus_speaker_diarization": {
        "environment": {
            "venv_dir": "services/speaker-diarization-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                ["{python}", "-m", "pip", "install", "torch", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu128"],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "services/speaker-diarization-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/campplus_speaker_diarization.json",
        "resources": [
            # 官方流水线由 configuration.json 引用以下 4 个包（说话人分离、
            # 声纹、变化点检测、VAD），全部预置到同一个 ModelScope 缓存，
            # 运行期直接命中本地缓存；revision 与运行期请求保持一致。
            {
                "kind": "modelscope_cache",
                "model_id": "iic/speech_campplus_speaker-diarization_common",
                "revision": "master",
                "cache_dir": "models/speaker-diarization/modelscope-cache",
            },
            {
                "kind": "modelscope_cache",
                "model_id": "damo/speech_campplus_sv_zh-cn_16k-common",
                "revision": "master",
                "cache_dir": "models/speaker-diarization/modelscope-cache",
            },
            {
                "kind": "modelscope_cache",
                "model_id": "damo/speech_campplus-transformer_scl_zh-cn_16k-common",
                "revision": "master",
                "cache_dir": "models/speaker-diarization/modelscope-cache",
            },
            {
                "kind": "modelscope_cache",
                "model_id": "damo/speech_fsmn_vad_zh-cn-16k-common-pytorch",
                "revision": "v2.0.2",
                "cache_dir": "models/speaker-diarization/modelscope-cache",
            },
        ],
    },
    "tiger-dnr": {
        "source": {
            "url": "https://github.com/JusperLee/TIGER.git",
            "target": "models/tiger/repo",
            "revision": "9f18d4a10a7137e1ce8052cfb62215179f1287b6",
        },
        "environment": {
            "venv_dir": "services/tiger-dnr-service/.venv",
            "setup_commands": [
                ["{python}", "-m", "pip", "install", "-U", "pip"],
                ["{python}", "-m", "pip", "install", "torch", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu128"],
                # 官方 requirements.txt 含 triton/wandb/speechbrain 等训练或
                # Windows 不可用包；这里按服务声明的推理依赖安装最小集合
                [
                    "{python}",
                    "-m",
                    "pip",
                    "install",
                    "huggingface-hub",
                    "librosa",
                    "lightning-utilities",
                    "numpy",
                    "packaging",
                    "pytorch-lightning",
                    "rich",
                    "safetensors",
                    "scipy",
                    "soundfile",
                    "torch-complex",
                    "torchmetrics",
                    "typeguard",
                ],
                ["{python}", "-m", "pip", "install", "-e", "bobogen-protocol"],
                ["{python}", "-m", "pip", "install", "-e", "services/tiger-dnr-service"],
            ],
        },
        "installation_marker": "runtime/model-install-state/tiger-dnr.json",
        "resources": [
            {
                # 服务解码音频时调用 ffmpeg 命令行，必须随目录自带一份，
                # 否则整目录拷贝到没有系统 ffmpeg 的机器上无法运行
                "kind": "ffmpeg_shared_zip",
                "url": "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-10-31-12-59/ffmpeg-n8.1.3-27-g8dca1586f4-win64-lgpl-shared-8.1.zip",
                "sha256": "5cef7bc48e513f3cee7c881e8b2999d835541edb1846c3e89443a67f8f8556ab",
                "cache_path": "runtime/model-download-cache/ffmpeg-n8.1-win64-lgpl-shared-20261031.zip",
                "target": "services/tiger-dnr-service/.venv/ffmpeg",
                "package_glob": "ffmpeg-*-win64-lgpl-shared-*",
            },
            {
                "kind": "hf_snapshot_cache",
                "repo_id": "JusperLee/TIGER-DnR",
                "revision": "b7a59560bbca10febbcd46fb01600f868e587f57",
                "cache_dir": "models/tiger/TIGER-DnR",
            }
        ],
    },
}


ProgressCallback = Callable[[InstallProgress], None]


def is_resource_path_ready(repo_root: Path, relative_path: str) -> bool:
    """Return whether a manifest path contains usable resource data.

    A directory created by an interrupted download is not a valid resource by
    itself.  Files must be non-empty and directories must contain at least one
    entry.  The manifest is internal, but keeping the root check here prevents
    a future catalog edit from accidentally inspecting outside the service.
    """

    root = repo_root.resolve()
    candidate = (root / relative_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"安装清单路径越过服务根目录: {relative_path}") from exc

    if candidate.is_file():
        return candidate.stat().st_size > 0
    if candidate.is_dir():
        visible_entries = [entry for entry in candidate.iterdir() if not entry.name.startswith(".")]
        for entry in visible_entries:
            if entry.is_file() and entry.stat().st_size > 0:
                return True
            if entry.is_dir() and any(
                nested for nested in entry.iterdir() if not nested.name.startswith(".")
            ):
                return True
        return False
    return False


# 独立 .venv 必须包含这些核心运行包，只有 Python 解释器但缺少依赖时
# 状态标记为 partial，避免误报 ready 后启动空等超时。
VENV_CORE_PACKAGES: tuple[str, ...] = ("uvicorn", "fastapi")


def find_venv_site_packages(
    repo_root: Path, installation_environment: str
) -> Path | None:
    """定位虚拟环境的 site-packages 目录，不执行子进程。"""
    root = repo_root.resolve()
    python_path = (root / installation_environment).resolve()
    try:
        python_path.relative_to(root)
    except ValueError:
        return None
    venv_dir = python_path.parent.parent
    candidates = [venv_dir / "Lib" / "site-packages"]
    lib_dir = venv_dir / "lib"
    if lib_dir.is_dir():
        candidates.extend(
            sorted(path for path in lib_dir.glob("python*/site-packages") if path.is_dir())
        )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def find_missing_venv_core_packages(
    repo_root: Path,
    installation_environment: str,
    packages: Iterable[str] = VENV_CORE_PACKAGES,
) -> list[str]:
    """返回 site-packages 中缺失的核心运行包名称；目录不存在时全部视为缺失。"""
    site_packages = find_venv_site_packages(repo_root, installation_environment)
    if site_packages is None:
        return list(packages)
    try:
        names = {entry.name.lower() for entry in site_packages.iterdir()}
    except OSError:
        return list(packages)

    missing: list[str] = []
    for package in packages:
        normalized = package.lower().replace("_", "-")
        module_name = normalized.replace("-", "_")
        if module_name in names or f"{module_name}.py" in names:
            continue
        prefix = f"{normalized}-"
        if any(
            name.startswith(prefix) and name.endswith(".dist-info")
            for name in names
        ):
            continue
        missing.append(package)
    return missing


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _progress_fraction(value: float | None) -> float | None:
    """把阶段进度裁剪到 0.0–1.0，保留 4 位小数便于 JSON 展示。"""

    if value is None:
        return None
    return round(max(0.0, min(1.0, float(value))), 4)


def _progress_snapshot(
    fraction: float | None,
    message: str,
    *,
    transferred_bytes: int | None = None,
    total_bytes: int | None = None,
    bytes_per_second: float | None = None,
    eta_seconds: float | None = None,
) -> dict:
    """构造 job.progress：fraction/message 保持旧语义，字节/速度/ETA 未知时为 None。"""

    return {
        "fraction": _progress_fraction(fraction),
        "message": message,
        "transferred_bytes": transferred_bytes,
        "total_bytes": total_bytes,
        "bytes_per_second": bytes_per_second,
        "eta_seconds": eta_seconds,
    }


class ModelInstaller:
    """Execute one allow-listed model resource plan inside ``repo_root``."""

    def __init__(self, repo_root: Path):
        self.repo_root = repo_root.resolve()
        self._source_config = ModelSourceConfig()
        self._hf_token: str | None = None
        self._cancel = _InstallCancellation()
        # pip 索引测速结果缓存：(单调时钟, 排序后的地址)。同一次安装内复用，
        # 避免每条依赖命令都重新探测一遍。
        self._pip_index_cache: tuple[float, list[str]] | None = None
        # 当前模型的内部服务虚拟环境解释器，由 run() 在准备环境后记录。
        # 资源下载子进程需要优先使用它（里面装有 huggingface_hub 等模型依赖），
        # 而不是 Gateway 自身的解释器。
        self._model_python_path: Path | None = None
        # 解释器是否可导入指定模块的探测缓存，同一次安装内复用。
        self._python_module_cache: dict[tuple[str, str], bool] = {}

    def _check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise ModelInstallCancelledError("已取消安装")

    def _sleep_or_cancel(self, seconds: float) -> None:
        """等待重试间隔；一旦用户取消立即唤醒并抛出取消异常。"""

        if self._cancel.wait(seconds):
            raise ModelInstallCancelledError("已取消安装")

    def run(
        self,
        model: dict,
        operation: str,
        progress: ProgressCallback,
        mirror: str | None = None,
        source_config: ModelSourceConfig | Mapping[str, object] | None = None,
        hf_token: str | None = None,
        cancel_token: _InstallCancellation | None = None,
    ) -> None:
        if operation not in {"download", "repair"}:
            raise ModelInstallError(f"不支持的资源操作: {operation}")

        self._cancel = cancel_token or _InstallCancellation()
        self._check_cancelled()
        self._source_config = self._resolve_source_config(mirror, source_config)
        self._pip_index_cache = None
        self._python_module_cache = {}

        # Hugging Face 的 xet 传输在部分网络下会长时间卡住（并发被压到 1、
        # 反复重试却不落盘）。默认关闭，改用普通 HTTPS 下载；如需启用可显式
        # 设置 HF_HUB_DISABLE_XET=0。
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

        model_id = model["id"]
        self._hf_token = hf_token if requires_huggingface_token(model_id) else None
        plan = MODEL_INSTALL_PLANS.get(model_id)
        if plan is None:
            raise ModelInstallError(f"模型 {model_id} 没有固定安装清单")

        source = plan.get("source")
        if source:
            progress(InstallProgress("source", "下载官方仓库"))
            self._ensure_source(source, progress)

        env_config = plan.get("environment")
        env_ready = True
        python_path = None
        missing_dependencies: list[str] = []
        self._model_python_path = None
        if env_config:
            venv_dir = self._safe_path(env_config["venv_dir"])
            python_path = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            self._model_python_path = python_path
            python_exists = python_path.is_file()
            if python_exists:
                missing_dependencies = self._missing_core_dependencies(python_path)
            # .venv 缺少核心运行包时同样视为环境未就绪，绝不能因权重和旧
            # marker 存在就短路返回；否则修复/安装不会重新执行依赖安装。
            env_ready = python_exists and not missing_dependencies

        missing_paths = [
            path
            for path in model.get("required_paths", [])
            if not is_resource_path_ready(self.repo_root, path)
        ]
        marker_path = plan.get("installation_marker")
        marker_ready = marker_path is None or is_resource_path_ready(self.repo_root, marker_path)
        install_complete = marker_ready and not missing_dependencies
        resources_ready = not missing_paths and marker_ready
        if not missing_paths and env_ready and install_complete:
            if operation == "repair" and env_config:
                # 修复：资源已就绪，只重跑环境依赖，补齐缺失的运行期依赖（不重下资源）
                progress(InstallProgress("environment", "修复：重新安装依赖"))
                python_path = self._ensure_environment(env_config, progress)
                self._install_dependencies(env_config, python_path, progress, mirror=mirror)
                self._verify_core_dependencies(python_path)
                self._write_installation_marker(model_id, plan)
                progress(InstallProgress("done", "安装完成"))
                return
            self._write_installation_marker(model_id, plan)
            progress(InstallProgress("verify", "资源已经完整，无需重复下载；固定版本保持不变"))
            return
        if not missing_paths and missing_dependencies:
            progress(
                InstallProgress(
                    "environment",
                    f"检测到虚拟环境缺少核心运行依赖（{'、'.join(missing_dependencies)}），"
                    "跳过资源下载并补装依赖",
                )
            )
        elif not missing_paths and env_ready and not install_complete:
            progress(InstallProgress("environment", "检测到未完成的安装，继续准备依赖"))

        if env_config:
            progress(InstallProgress("environment", "准备 Python 环境"))
            python_path = self._ensure_environment(env_config, progress)

            progress(InstallProgress("dependencies", "安装官方依赖"))
            self._install_dependencies(env_config, python_path, progress, mirror=mirror)
            self._verify_core_dependencies(python_path)

        resources = plan.get("resources", [])
        if resources_ready:
            # 权重资源与安装记录都已完整，只需补装依赖，跳过重复下载。
            progress(InstallProgress("verify", "已有权重资源完整，跳过重复下载"))
        for index, resource in enumerate([] if resources_ready else resources, start=1):
            self._check_cancelled()
            progress(InstallProgress("download", f"处理官方资源 {index}/{len(resources)}"))
            last_error: Exception | None = None
            for attempt in range(1, RESOURCE_DOWNLOAD_ATTEMPTS + 1):
                self._check_cancelled()
                try:
                    self._download_resource_with_isolation(resource, progress)
                except ModelInstallCancelledError:
                    raise
                except Exception as exc:  # 网络类错误统一重试
                    self._check_cancelled()
                    last_error = exc
                    if _is_authentication_error(exc):
                        # gated 仓库/无效令牌：重试不会成功，直接进入失败处理
                        break
                    if attempt < RESOURCE_DOWNLOAD_ATTEMPTS:
                        delay = RESOURCE_DOWNLOAD_RETRY_DELAY_SECONDS * attempt
                        progress(
                            InstallProgress(
                                "download",
                                f"资源 {index}/{len(resources)} 下载失败（第 {attempt} 次），"
                                f"{delay} 秒后自动重试: {exc}",
                            )
                        )
                        self._sleep_or_cancel(delay)
                    continue
                last_error = None
                break
            if last_error is not None:
                self._check_cancelled()
                if requires_huggingface_token(model_id):
                    raise ModelInstallError(
                        f"{last_error}\n提示：{model_id} 的权重托管在 Hugging Face 且为受限（gated）模型，"
                        "请先在模型页面同意许可协议，并在客户端保存有效的 Hugging Face Token 后重试。"
                    ) from last_error
                raise last_error

        missing_paths = [
            path
            for path in model.get("required_paths", [])
            if not is_resource_path_ready(self.repo_root, path)
        ]
        if missing_paths:
            formatted = "、".join(missing_paths[:5])
            suffix = " …" if len(missing_paths) > 5 else ""
            raise ModelInstallError(f"安装完成后仍缺少: {formatted}{suffix}")

        self._write_installation_marker(model_id, plan)
        progress(InstallProgress("done", "安装完成"))

    def _missing_core_dependencies(self, python_path: Path) -> list[str]:
        resolved = python_path.resolve()
        try:
            relative = resolved.relative_to(self.repo_root).as_posix()
        except ValueError:
            return []
        return find_missing_venv_core_packages(self.repo_root, relative)

    def _verify_core_dependencies(self, python_path: Path) -> None:
        if not python_path.is_file():
            return
        remaining = self._missing_core_dependencies(python_path)
        if remaining:
            raise ModelInstallError(
                f"依赖安装完成后仍缺少核心运行依赖: {'、'.join(remaining)}"
            )

    def _write_installation_marker(self, model_id: str, plan: dict) -> None:
        relative_path = plan.get("installation_marker")
        if not relative_path:
            return

        marker = self._safe_path(relative_path)
        marker.parent.mkdir(parents=True, exist_ok=True)
        source = plan.get("source") or {}
        environment = plan.get("environment") or {}
        payload = {
            "model_id": model_id,
            "source": {
                "target": source.get("target"),
                "revision": source.get("revision"),
            },
            "environment": {"venv_dir": environment.get("venv_dir")},
            "installed_at": _utc_now(),
        }
        partial = marker.with_name(f".{marker.name}.part")
        try:
            partial.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            partial.replace(marker)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            raise ModelInstallError(f"无法写入模型安装记录: {marker}") from exc

    def weights_marker_path(self, model_id: str) -> str:
        return f"runtime/model-install-state/{model_id}.weights.json"

    def write_weights_marker(self, model_id: str) -> None:
        """记录“官方权重已成功预取/加载”。

        只有 warmup 成功（权重确实存在且可用）后才会调用，因此该文件是
        upstream_managed 模型“已安装”判定的必要依据。
        """
        marker = self._safe_path(self.weights_marker_path(model_id))
        marker.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "model_id": model_id,
            "weights_prefetched": True,
            "prefetched_at": _utc_now(),
        }
        partial = marker.with_name(f".{marker.name}.part")
        try:
            partial.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            partial.replace(marker)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            raise ModelInstallError(f"无法写入权重预取记录: {marker}") from exc

    @staticmethod
    def _resolve_source_config(
        mirror: str | None,
        source_config: ModelSourceConfig | Mapping[str, object] | None,
    ) -> ModelSourceConfig:
        if source_config is not None:
            if isinstance(source_config, ModelSourceConfig):
                return source_config
            try:
                return ModelSourceConfig.from_mapping(source_config)
            except ModelSourceConfigError as exc:
                raise ModelInstallError(str(exc)) from exc
        if mirror is None:
            return ModelSourceConfig()
        try:
            # 老接口的 mirror 参数等价于「总开关打开」：两个新开关同时生效，
            # 保持改造前的行为（HF 走镜像 + pip 走镜像）。
            return ModelSourceConfig.from_mapping(
                {
                    "modelscope_enabled": bool(mirror),
                    "pip_mirror_enabled": bool(mirror),
                    "hf_endpoint": mirror or None,
                }
            )
        except ModelSourceConfigError as exc:
            raise ModelInstallError(str(exc)) from exc

    def _stop_stale_venv_processes(self, venv_dir: Path) -> None:
        """结束可执行文件位于该虚拟环境内的残留进程。

        gateway 被强制结束（或用户点停止）后，pip / git 子进程可能变成孤儿继续运行，
        锁住 venv 内的 python.exe，导致重建虚拟环境时删不掉目录、安装永久失败。
        这里只终止路径落在该 venv 下的进程，不碰其它 Python。
        """

        if os.name != "nt":
            return
        script = (
            "$items = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and "
            "$_.ExecutablePath.StartsWith($env:BOBOGEN_VENV_PATH, 'IgnoreCase') }; "
            "$items | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; "
            "$_.ProcessId }"
        )
        env = os.environ.copy()
        env["BOBOGEN_VENV_PATH"] = str(venv_dir)
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return
        ended = [line.strip() for line in (result.stdout or "").splitlines() if line.strip().isdigit()]
        if ended:
            LOGGER.warning("结束占用虚拟环境的残留进程: %s", ", ".join(ended))

    def _ensure_environment(self, env_config: dict, progress: ProgressCallback) -> Path:
        venv_dir = self._safe_path(env_config["venv_dir"])
        python_exe = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        config_file = venv_dir / "pyvenv.cfg"
        if python_exe.is_file() and not config_file.is_file():
            # 半成品虚拟环境（只剩 python.exe、缺 pyvenv.cfg）启动时直接报 "No pyvenv.cfg file"（退出码 106），
            # 后面每条依赖命令都会失败；只看 python.exe 是否存在会让这种状态永远无法自愈，因此在这里重建。
            progress(InstallProgress("environment", "检测到不完整的 Python 虚拟环境，正在重新创建"))
            self._stop_stale_venv_processes(venv_dir)
            _remove_tree(venv_dir)
            if python_exe.exists():
                raise ModelInstallError(
                    f"无法删除残留的虚拟环境: {venv_dir}（请关闭占用该目录的程序后重试）"
                )
        if not python_exe.is_file():
            progress(InstallProgress("environment", f"创建 Python 虚拟环境: {venv_dir}"))
            venv_dir.parent.mkdir(parents=True, exist_ok=True)
            self._run_command([sys.executable, "-m", "venv", str(venv_dir)], self.repo_root, progress)
        if not python_exe.is_file() or not config_file.is_file():
            raise ModelInstallError(f"虚拟环境创建失败: {venv_dir}（缺少 python.exe 或 pyvenv.cfg）")
        return python_exe

    def _install_dependencies(
        self,
        env_config: dict,
        python_exe: Path,
        progress: ProgressCallback,
        mirror: str | None = None,
    ) -> None:
        setup_commands = env_config.get("setup_commands", [])
        filtered_requirements = env_config.get("filtered_requirements")
        if filtered_requirements:
            self._prepare_filtered_requirements(filtered_requirements, progress)
        env = os.environ.copy()
        if mirror:
            env["HF_ENDPOINT"] = mirror
        elif self._source_config.modelscope_enabled:
            if self._source_config.hf_endpoint:
                env["HF_ENDPOINT"] = self._source_config.hf_endpoint
            if self._source_config.modelscope_domain:
                env["MODELSCOPE_DOMAIN"] = self._source_config.modelscope_domain
        # pip 镜像与模型源完全独立：只由 pip_mirror_enabled 决定。
        # 这里只注入环境变量，不修改 setup_commands 里的 --index-url。
        if self._source_config.pip_mirror_enabled and self._source_config.pip_index_url:
            env["PIP_INDEX_URL"] = self._source_config.pip_index_url
        # 境内源必须绕过本机代理：pip 会继承系统代理，把阿里云等境内镜像绕到
        # 境外出口（实测 51 KB/s，直连可达数 MB/s）。download.pytorch.org 等
        # 境外源不在名单内，仍按原样走代理。
        add_no_proxy_hosts(
            env,
            url_hostnames(
                env.get("HF_ENDPOINT"),
                env.get("MODELSCOPE_DOMAIN"),
                env.get("PIP_INDEX_URL"),
            ),
        )
        for cmd in setup_commands:
            resolved_cmd = []
            for arg in cmd:
                if arg == "{python}":
                    resolved_cmd.append(str(python_exe))
                elif arg.startswith(("models/", "services/", "bobogen-")):
                    resolved_cmd.append(str(self._safe_path(arg)))
                else:
                    resolved_cmd.append(arg)
            progress(InstallProgress("dependencies", f"执行依赖命令: {' '.join(resolved_cmd)}"))
            self._run_pip_command(resolved_cmd, env, progress)

    def _pip_index_candidates(self) -> list[str]:
        """当前配置下可参与选源的 pip 索引；未开镜像时返回空。"""

        if not (self._source_config.pip_mirror_enabled and self._source_config.pip_index_url):
            return []
        return pip_index_candidates(self._source_config.pip_index_url)

    def _ordered_pip_indexes(
        self,
        candidates: list[str],
        progress: ProgressCallback,
    ) -> list[str]:
        """按实测吞吐给候选源排序，测速不可用时退回原始顺序。"""

        cached = self._pip_index_cache
        if cached is not None and time.monotonic() - cached[0] < 600:
            return cached[1]
        if os.environ.get("BOBOGEN_PIP_PROBE", "1") == "0":
            return candidates
        try:
            results = probe_indexes(candidates)
        except Exception as exc:  # noqa: BLE001 - 探测失败不应阻断安装
            LOGGER.warning("pip 索引测速失败，按默认顺序尝试: %s", exc)
            return candidates
        ordered = rank_indexes(results, candidates)
        parts: list[str] = []
        for result in results:
            label = pip_index_label(str(result.get("url")))
            rate = result.get("bytes_per_second")
            if result.get("ok") and isinstance(rate, int):
                parts.append(f"{label} {rate / 1024:.0f} KB/s")
            else:
                parts.append(f"{label} 不可用")
        progress(InstallProgress("dependencies", "pip 源实测: " + "，".join(parts)))
        self._pip_index_cache = (time.monotonic(), ordered)
        return ordered

    def _run_pip_command(
        self,
        args: list[str],
        env: dict[str, str],
        progress: ProgressCallback,
    ) -> None:
        """执行 pip 命令：按实测顺序选源，失败时自动换下一个。

        带显式 ``--index-url`` 的命令（例如 torch 的官方下载站）不参与换源，
        否则会覆盖调用方明确指定的源。
        """

        candidates = self._pip_index_candidates()
        has_explicit_index = any(
            arg in ("-i", "--index-url") or arg.startswith("--index-url=")
            for arg in args
        )
        if not candidates or has_explicit_index or not _is_pip_install(args):
            self._run_command(args, self.repo_root, progress, env=env)
            return
        ordered = self._ordered_pip_indexes(candidates, progress)
        last_error: ModelInstallError | None = None
        for position, index_url in enumerate(ordered, start=1):
            attempt_env = dict(env)
            attempt_env["PIP_INDEX_URL"] = index_url
            add_no_proxy_hosts(attempt_env, url_hostnames(index_url))
            label = pip_index_label(index_url)
            if position > 1:
                progress(InstallProgress("dependencies", f"改用备用 pip 源重试: {label}"))
            try:
                self._run_command(args, self.repo_root, progress, env=attempt_env)
                return
            except ModelInstallError as exc:
                last_error = exc
                LOGGER.warning("pip 源 %s 安装失败: %s", label, exc)
                progress(InstallProgress("dependencies", f"pip 源 {label} 失败，尝试下一个"))
        assert last_error is not None
        raise last_error

    def _prepare_filtered_requirements(self, spec: dict, progress: ProgressCallback) -> None:
        """生成去掉指定包的上游 requirements 副本，供 pip 安装其余依赖。"""

        source = self._safe_path(spec["source"])
        target = self._safe_path(spec["target"])
        excluded = [str(name) for name in spec.get("exclude", ())]
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise ModelInstallError(f"无法读取上游依赖清单: {source}") from exc

        filtered = _filter_requirements_text(text, excluded)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.part")
        try:
            partial.write_text(filtered, encoding="utf-8")
            partial.replace(target)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            raise ModelInstallError(f"无法写入依赖清单: {target}") from exc
        progress(
            InstallProgress(
                "dependencies",
                f"生成依赖清单（跳过 {'、'.join(excluded)}）: {target.name}",
            )
        )

    def _safe_path(self, relative_path: str) -> Path:
        candidate = (self.repo_root / relative_path).resolve()
        try:
            candidate.relative_to(self.repo_root)
        except ValueError as exc:
            raise ModelInstallError(f"安装清单路径越过服务根目录: {relative_path}") from exc
        return candidate

    def _ensure_source(self, source: dict, progress: ProgressCallback) -> None:
        target = self._safe_path(source["target"])
        revision = source["revision"]
        if (target / ".git").is_dir():
            current = self._git_revision(target)
            if current != revision:
                raise ModelInstallError(
                    f"源码已存在但版本不匹配: {target} 当前 {current or '未知'}，清单要求 {revision}。"
                    "不会自动覆盖，请使用对应的服务版本清单处理。"
                )
            self._init_submodules(target, progress)
            progress(InstallProgress("source", f"官方源码已存在并匹配固定版本 {revision[:8]}"))
            return

        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise ModelInstallError(f"源码目录已存在但不是受管仓库，拒绝覆盖: {target}")

        target.parent.mkdir(parents=True, exist_ok=True)
        staging_parent = Path(tempfile.mkdtemp(prefix=f".{target.name}.install-", dir=target.parent))
        staging_target = staging_parent / "repo"
        progress(InstallProgress("source", f"克隆官方仓库并切换到固定版本 {revision[:8]}"))
        try:
            self._clone_source_pinned(source["url"], staging_target, revision, progress)
            self._init_submodules(staging_target, progress)
            if target.exists():
                # The target was verified empty above.  Leave a non-empty path
                # untouched if something changed it while cloning.
                if not target.is_dir() or any(target.iterdir()):
                    raise ModelInstallError(f"源码目录在安装期间发生变化，拒绝覆盖: {target}")
                target.rmdir()
            staging_target.replace(target)
        finally:
            _remove_tree(staging_parent)

    def _clone_source_pinned(
        self,
        url: str,
        staging_target: Path,
        revision: str,
        progress: ProgressCallback,
    ) -> None:
        """浅克隆固定版本；浅克隆拿不到该提交时回退为完整克隆。"""

        # 只取默认分支末端 + 目标提交，避免把整个仓库历史（大仓库可达数百
        # MB）都下载下来；--progress 让 git 在 stderr 周期性输出进度，供下面
        # 解析成百分比和速度。
        self._retry_git_clone(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--no-tags",
                "--single-branch",
                "--progress",
                url,
                str(staging_target),
            ],
            staging_target,
            progress,
            "克隆官方仓库",
        )
        # 浅克隆默认只包含默认分支 HEAD；清单锁定的往往是历史提交，因此再按
        # 提交单独 fetch。部分服务端会拒绝按 SHA 浅拉取单个提交，失败时忽略，
        # 交给 checkout 判断（HEAD 可能正好就是目标版本）。
        try:
            self._run_git_command(
                [
                    "git",
                    "-C",
                    str(staging_target),
                    "fetch",
                    "--depth",
                    "1",
                    "--progress",
                    "origin",
                    revision,
                ],
                progress,
                label="拉取固定版本提交",
                parse_progress=True,
            )
        except _GitCommandTimeoutError:
            progress(
                InstallProgress("source", f"拉取固定版本提交超时，尝试直接切换到 {revision[:8]}")
            )
        except ModelInstallError as exc:
            progress(
                InstallProgress(
                    "source",
                    f"服务端未返回固定版本提交，尝试直接切换到 {revision[:8]}: {exc}",
                )
            )

        try:
            self._run_git_command(
                ["git", "-C", str(staging_target), "checkout", "--detach", revision],
                progress,
                label=f"切换到固定版本 {revision[:8]}",
                parse_progress=True,
            )
        except ModelInstallError as exc:
            # 目标提交不在浅克隆历史里（清单指向更早的 tag/commit）时，删除
            # staging 后回退为完整克隆再试一次。
            progress(
                InstallProgress(
                    "source",
                    f"浅克隆不包含固定版本 {revision[:8]}，回退为完整克隆: {exc}",
                )
            )
            _remove_tree(staging_target)
            self._retry_git_clone(
                ["git", "clone", "--progress", url, str(staging_target)],
                staging_target,
                progress,
                "完整克隆官方仓库",
            )
            self._run_git_command(
                ["git", "-C", str(staging_target), "checkout", "--detach", revision],
                progress,
                label=f"切换到固定版本 {revision[:8]}",
                parse_progress=True,
            )

    def _retry_git_clone(
        self,
        args: list[str],
        staging_target: Path,
        progress: ProgressCallback,
        label: str,
    ) -> None:
        """执行 clone，网络类失败时按固定间隔自动重试。"""

        attempts = len(GIT_CLONE_RETRY_DELAYS_SECONDS) + 1
        last_error: ModelInstallError | None = None
        for attempt in range(1, attempts + 1):
            if staging_target.exists():
                _remove_tree(staging_target)
            if staging_target.exists():
                raise ModelInstallError(
                    f"{label}无法开始：上次失败留下的目录清理不掉: {staging_target}"
                )
            try:
                self._run_git_command(args, progress, label=label, parse_progress=True)
                return
            except _GitCommandTimeoutError:
                # 超时说明链路长时间无进展，重试只会再等一个超时周期，直接失败
                raise
            except ModelInstallError as exc:
                self._check_cancelled()
                last_error = exc
                if attempt >= attempts:
                    break
                delay = GIT_CLONE_RETRY_DELAYS_SECONDS[attempt - 1]
                progress(
                    InstallProgress(
                        "source",
                        f"{label}失败（第 {attempt} 次），{delay} 秒后自动重试: {exc}",
                    )
                )
                self._sleep_or_cancel(delay)
        assert last_error is not None
        raise last_error

    def _report_git_progress_line(
        self,
        line: str,
        progress: ProgressCallback,
        label: str,
        seen: dict[str, int],
    ) -> None:
        """把 git 的进度行转换成带百分比和速度的 InstallProgress。"""

        match = _GIT_PROGRESS_PATTERN.match(line)
        if match is None:
            if line.startswith(("fatal:", "error:")):
                progress(InstallProgress("source", f"{label}: {line}"))
            return

        phase = match.group("phase")
        percent = int(match.group("percent"))
        # git 会重复输出同一百分比（甚至同一秒多次），只上报变化后的值
        if seen.get(phase) == percent:
            return
        seen[phase] = percent

        message = f"{label} {percent}%"
        current = match.group("current")
        total = match.group("total")
        if current and total:
            message += f"（{current}/{total}）"
        size = match.group("size")
        if size:
            message += f" {size}"
        speed = match.group("speed")
        if speed:
            message += f" {speed}"

        phase_range = _GIT_PROGRESS_PHASE_RANGES.get(phase)
        if phase_range is None:
            fraction = percent / 100
        else:
            start, end = phase_range
            fraction = start + (end - start) * percent / 100
        size_bytes = _parse_git_size(size)
        speed_bytes = _parse_git_size(speed)
        progress(
            InstallProgress(
                "source",
                message,
                fraction,
                transferred_bytes=int(size_bytes) if size_bytes is not None else None,
                bytes_per_second=round(speed_bytes, 1) if speed_bytes is not None else None,
            )
        )

    def _run_git_command(
        self,
        args: list[str],
        progress: ProgressCallback,
        *,
        label: str | None = None,
        timeout: int = GIT_COMMAND_TIMEOUT_SECONDS,
        parse_progress: bool = False,
    ) -> None:
        """执行一条 git 命令：带超时、进度解析和中文错误信息。"""

        self._check_cancelled()
        label = label or "git 命令"
        env = _git_environment()
        try:
            process = subprocess.Popen(
                args,
                cwd=self.repo_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            raise ModelInstallError(f"无法执行 {label}: {args[0]}: {exc}") from exc

        if not self._cancel.register(process):
            raise ModelInstallCancelledError("已取消安装")
        state_lock = threading.Lock()
        state = {"finished": False, "timed_out": False}

        def kill_process_tree() -> None:
            with state_lock:
                if state["finished"]:
                    return
                state["timed_out"] = True
            self._terminate_process(process)

        watchdog = threading.Timer(timeout, kill_process_tree)
        watchdog.daemon = True
        watchdog.start()
        tail: list[str] = []
        seen: dict[str, int] = {}
        return_code: int | None = None
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                line = raw.strip()
                if not line:
                    continue
                tail.append(line)
                if len(tail) > 10:
                    del tail[0]
                if parse_progress:
                    self._report_git_progress_line(line, progress, label, seen)
                elif line.startswith(("fatal:", "error:")):
                    progress(InstallProgress("source", f"{label}: {line}"))
            return_code = process.wait()
        finally:
            watchdog.cancel()
            with state_lock:
                state["finished"] = True
            self._cancel.unregister(process)
            if process.stdout is not None:
                process.stdout.close()
            if process.poll() is None:
                self._terminate_process(process)

        if self._cancel.is_set():
            raise ModelInstallCancelledError("已取消安装")
        if state["timed_out"] and return_code != 0:
            raise _GitCommandTimeoutError(
                f"{label}超过 {timeout} 秒仍未完成，已终止；请检查网络后重试。"
            )
        if return_code != 0:
            detail = "；".join(tail[-5:]) or "无输出"
            hint = ""
            if "git-lfs" in detail or "filter.lfs" in detail:
                hint = (
                    "（该仓库使用 Git LFS，但本地 Git 运行时不含 git-lfs；"
                    "安装器已尝试关闭 LFS 过滤，若仍失败请更新本地模型服务版本后重试）"
                )
            raise ModelInstallError(f"{label}失败（退出码 {return_code}）: {detail}{hint}")

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        """结束进程树；Windows 下子进程需要 taskkill /T /F 才会一起退出。"""

        _terminate_process_tree(process)

    def _init_submodules(self, target: Path, progress: ProgressCallback) -> None:
        if not (target / ".gitmodules").is_file():
            return
        progress(InstallProgress("source", "初始化官方子模块"))
        self._run_git_command(
            ["git", "-C", str(target), "submodule", "update", "--init", "--recursive"],
            progress,
            label="初始化官方子模块",
        )

    def _git_revision(self, target: Path) -> str | None:
        completed = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "HEAD"],
            cwd=self.repo_root,
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            return None
        return completed.stdout.strip() or None

    def _should_isolate_resource_download(self) -> bool:
        """是否把资源下载放进独立子进程执行。

        生产环境始终使用子进程，用户点击停止时可以直接强杀子进程树，不会被
        huggingface_hub / urllib 阻塞的 socket 读取卡住。单元测试会注入
        ``_download_resource`` / ``_hf_module`` 等替身，这些情况保持进程内
        调用，避免破坏用替身精确断言参数和重试次数的测试。
        """

        if type(self) is not ModelInstaller:
            return False
        overrides = (
            "_download_resource",
            "_download_hf_snapshot_local",
            "_download_hf_snapshot_cache",
            "_download_hf_files",
            "_download_modelscope_cache",
            "_download_url_zip_extract",
            "_download_ffmpeg_shared_zip",
            "_download_file_to_path",
            "_hf_module",
            "_run_command",
            "_run_git_command",
            "_ensure_source",
            "_ensure_environment",
            "_install_dependencies",
        )
        return not any(name in self.__dict__ for name in overrides)

    def _download_resource_with_isolation(
        self, resource: dict, progress: ProgressCallback
    ) -> None:
        self._check_cancelled()
        if not self._should_isolate_resource_download():
            self._download_resource(resource, progress)
            return
        self._download_resource_in_subprocess(resource, progress)

    @staticmethod
    def _resource_needs_huggingface_hub(resource: Mapping) -> bool:
        return resource.get("kind") in {"hf_snapshot_local", "hf_snapshot_cache", "hf_files"}

    def _python_has_module(self, python: str, module: str) -> bool:
        """探测解释器能否导入指定模块；结果在同一次安装内缓存。"""

        key = (str(Path(python).resolve()), module)
        cached = self._python_module_cache.get(key)
        if cached is not None:
            return cached
        try:
            completed = subprocess.run(
                [python, "-c", f"import {module}"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            has_module = False
        else:
            has_module = completed.returncode == 0
        self._python_module_cache[key] = has_module
        return has_module

    def _service_venv_pythons(self) -> list[str]:
        """列出仓库内各模型服务虚拟环境的解释器，作为依赖回退候选。"""

        services_dir = self.repo_root / "services"
        relative = ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        candidates: list[str] = []
        try:
            entries = sorted(services_dir.glob(f"*/.venv/{relative}"))
        except OSError:
            return candidates
        for entry in entries:
            if entry.is_file():
                candidates.append(str(entry))
        return candidates

    def _resource_download_python(self, resource: Mapping) -> str:
        """为资源下载子进程选择解释器。

        Gateway 自身环境只保证运行 Gateway，不包含 huggingface_hub；真正需要
        HF 下载工具时优先使用当前模型服务的虚拟环境解释器，其次才是已安装
        huggingface_hub 的其他解释器，最后才回退到 Gateway 当前解释器。
        """

        if not self._resource_needs_huggingface_hub(resource):
            return sys.executable
        candidates: list[str] = []
        if self._model_python_path is not None and self._model_python_path.is_file():
            candidates.append(str(self._model_python_path))
        candidates.append(sys.executable)
        candidates.extend(self._service_venv_pythons())
        seen: set[str] = set()
        for candidate in candidates:
            normalized = os.path.normcase(str(Path(candidate).resolve()))
            if normalized in seen:
                continue
            seen.add(normalized)
            if self._python_has_module(candidate, "huggingface_hub"):
                return candidate
        if self._model_python_path is not None and self._model_python_path.is_file():
            return str(self._model_python_path)
        return sys.executable

    def _download_worker_env(self) -> dict[str, str]:
        """构造资源下载子进程环境。

        - 显式注入 UTF-8 与无缓冲变量，避免 Windows 默认 GBK 管道编码炸中文日志；
        - 把 bobogen-gateway 加入 PYTHONPATH，服务 venv 解释器也能导入 worker 依赖；
        - 透传父进程代理变量，并同步当前下载加速配置的 HF/ModelScope 端点；
        - 关闭 tqdm / HF 进度条，避免回车刷新刷屏塞满管道。
        """

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["TQDM_DISABLE"] = "1"
        env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        env.setdefault("HF_HUB_DISABLE_XET", "1")
        gateway_root = str(Path(__file__).resolve().parents[2])
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            gateway_root
            if not existing_pythonpath
            else gateway_root + os.pathsep + existing_pythonpath
        )
        if self._source_config.modelscope_enabled:
            if self._source_config.hf_endpoint:
                env["HF_ENDPOINT"] = self._source_config.hf_endpoint
            if self._source_config.modelscope_domain:
                env["MODELSCOPE_DOMAIN"] = self._source_config.modelscope_domain
        else:
            # 关闭加速时清理可能从父环境继承的旧端点，保持与进程内直连一致。
            env.pop("HF_ENDPOINT", None)
            env.pop("MODELSCOPE_DOMAIN", None)
        add_no_proxy_hosts(
            env,
            url_hostnames(env.get("HF_ENDPOINT"), env.get("MODELSCOPE_DOMAIN")),
        )
        return env

    def _download_resource_in_subprocess(
        self, resource: dict, progress: ProgressCallback
    ) -> None:
        self._check_cancelled()
        payload = {
            "repo_root": str(self.repo_root),
            "resource": resource,
            "source_config": self._source_config.to_dict(),
            "hf_token": self._hf_token,
        }
        worker_script = Path(__file__).with_name("model_download_worker.py")
        env = self._download_worker_env()
        python_executable = self._resource_download_python(resource)
        try:
            process = subprocess.Popen(
                [python_executable, str(worker_script)],
                cwd=str(self.repo_root),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            raise ModelInstallError(f"无法启动资源下载子进程: {exc}") from exc

        if not self._cancel.register(process):
            self._close_download_process(process)
            raise ModelInstallCancelledError("已取消安装")

        stderr_tail: deque[str] = deque(maxlen=40)

        def drain_stderr() -> None:
            stream = process.stderr
            if stream is None:
                return
            try:
                for raw in stream:
                    line = raw.rstrip()
                    if line:
                        stderr_tail.append(line)
            except (OSError, ValueError):
                pass

        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()
        done = False
        error_message: str | None = None
        try:
            try:
                if process.stdin is not None:
                    process.stdin.write(json.dumps(payload, ensure_ascii=False))
                    process.stdin.close()
            except (OSError, ValueError):
                pass
            assert process.stdout is not None
            for raw_line in process.stdout:
                if self._cancel.is_set():
                    raise ModelInstallCancelledError("已取消安装")
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                message_type = message.get("type")
                if message_type == "progress":
                    event_data = message.get("event")
                    if isinstance(event_data, dict):
                        progress(InstallProgress(**event_data))
                elif message_type == "error":
                    error_message = str(message.get("message") or "资源下载子进程失败")
                elif message_type == "done":
                    done = True
            return_code = process.wait()
        finally:
            if process.poll() is None:
                self._terminate_process(process)
            self._cancel.unregister(process)
            stderr_thread.join(timeout=1.0)
            self._close_download_process(process)
        if self._cancel.is_set():
            raise ModelInstallCancelledError("已取消安装")
        if error_message:
            raise ModelInstallError(error_message)
        if return_code != 0 or not done:
            detail = "；".join(list(stderr_tail)[-5:]) or "无输出"
            raise ModelInstallError(f"资源下载子进程失败（退出码 {return_code}）: {detail}")

    @staticmethod
    def _close_download_process(process: subprocess.Popen) -> None:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def _download_resource(self, resource: dict, progress: ProgressCallback) -> None:
        self._check_cancelled()
        kind = resource["kind"]
        # 镜像加速开启且资源声明了 ModelScope 等价仓库时，优先直连国内源。
        # 换源失败不能拖垮整次安装：提示一条中文状态后继续走原有 HF 路径。
        if kind in ("hf_snapshot_local", "hf_snapshot_cache") and self._modelscope_mapping(resource):
            try:
                self._download_modelscope_snapshot(resource, progress)
                return
            except ModelInstallCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 任何换源失败都回退 HF
                self._check_cancelled()
                LOGGER.warning(
                    "ModelScope 下载失败，回退 Hugging Face 源（%s）：%s",
                    resource.get("repo_id"),
                    exc,
                )
                progress(InstallProgress("weights", MODELSCOPE_FALLBACK_MESSAGE))
        if kind == "hf_snapshot_local":
            self._download_hf_snapshot_local(resource, progress)
        elif kind == "hf_snapshot_cache":
            self._download_hf_snapshot_cache(resource, progress)
        elif kind == "hf_files":
            self._download_hf_files(resource, progress)
        elif kind == "modelscope_cache":
            self._download_modelscope_cache(resource, progress)
        elif kind == "ffmpeg_shared_zip":
            self._download_ffmpeg_shared_zip(resource, progress)
        elif kind == "url_zip_extract":
            self._download_url_zip_extract(resource, progress)
        else:
            raise ModelInstallError(f"安装清单包含未知资源类型: {kind}")

    @staticmethod
    def _format_bytes(count: int) -> str:
        """把字节数格式化成便于展示的大小。"""

        if count >= 1024**3:
            return f"{count / 1024**3:.2f} GiB"
        if count >= 1024**2:
            return f"{count / 1024**2:.1f} MiB"
        if count >= 1024:
            return f"{count / 1024:.0f} KiB"
        return f"{count} B"

    def _download_progress_event(
        self,
        step: str,
        label: str,
        received: int,
        total: int | None,
        *,
        bytes_per_second: float | None = None,
        eta_seconds: float | None = None,
    ) -> InstallProgress:
        message = f"{label} {self._format_bytes(received)}"
        fraction: float | None = None
        if total:
            fraction = min(1.0, max(0.0, received / total))
            message += f" / {self._format_bytes(total)}（{fraction:.0%}）"
        return InstallProgress(
            step,
            message,
            fraction,
            transferred_bytes=received,
            total_bytes=total,
            bytes_per_second=bytes_per_second,
            eta_seconds=eta_seconds,
        )

    @staticmethod
    def _response_content_length(response) -> int | None:
        headers = getattr(response, "headers", None)
        value = headers.get("Content-Length") if headers is not None else None
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    def _download_file_to_path(
        self,
        url: str,
        destination: Path,
        progress: ProgressCallback,
        *,
        label: str,
        step: str = "weights",
        headers: dict[str, str] | None = None,
        timeout: int = 120,
    ) -> None:
        """下载 URL 到本地文件，并按已接收字节数上报进度。"""

        from urllib.request import Request, urlopen

        request = Request(url, headers=headers or {})
        received = 0
        total: int | None = None
        last_report = 0.0
        meter = _TransferRateMeter()
        with urlopen(request, timeout=timeout) as response, destination.open("wb") as output:
            total = self._response_content_length(response)
            while True:
                self._check_cancelled()
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                received += len(chunk)
                now = time.monotonic()
                if now - last_report < 1.0 and (total is None or received < total):
                    continue
                last_report = now
                speed, eta = meter.sample(received, total)
                progress(
                    self._download_progress_event(
                        step, label, received, total, bytes_per_second=speed, eta_seconds=eta
                    )
                )
        speed, eta = meter.sample(received, total)
        progress(
            self._download_progress_event(
                step, label, received, total, bytes_per_second=speed, eta_seconds=eta
            )
        )

    @staticmethod
    def _directory_usage(
        directory: Path,
        path_filter: Callable[[str], bool] | None = None,
    ) -> tuple[int, int]:
        """统计目录内容量（字节数、文件数），按 inode 去重硬链接/符号链接。

        ``path_filter`` 接收相对目录的 POSIX 路径，用于只统计本次资源真正需要的
        文件：目录里可能混有别的模型文件或 huggingface_hub 的 ``.cache`` 临时
        下载文件，全部算入会让进度在真正完成前就顶到分母并卡在 99%。
        """

        total = 0
        files = 0
        seen_inodes: set[tuple[int, int]] = set()
        try:
            for path in directory.rglob("*"):
                try:
                    if not path.is_file():
                        continue
                    if path_filter is not None:
                        relative = path.relative_to(directory).as_posix()
                        if not path_filter(relative):
                            continue
                    info = path.stat()
                except (OSError, ValueError):
                    continue
                inode = (getattr(info, "st_dev", 0), getattr(info, "st_ino", 0))
                if inode != (0, 0):
                    if inode in seen_inodes:
                        continue
                    seen_inodes.add(inode)
                total += info.st_size
                files += 1
        except OSError:
            pass
        return total, files

    @contextlib.contextmanager
    def _directory_progress(
        self,
        progress: ProgressCallback,
        *,
        label: str,
        step: str,
        directory: Path,
        interval: float = 2.0,
        total_bytes: int | None = None,
        baseline_bytes: int = 0,
        path_filter: Callable[[str], bool] | None = None,
    ) -> Iterator[None]:
        """后台轮询目录体积，为不暴露进度的 snapshot_download 提供粗略反馈。

        total_bytes 已知时按字节占比写入 fraction（状态列可显示百分比），
        未知时退回“已写入 X（N 个文件）”的旧口径。
        baseline_bytes 用于共享缓存目录：只有基线之后的增量才算本次下载量。
        path_filter 只统计本次资源需要的文件，排除共享目录里的其它资源与
        huggingface_hub 的 .cache 临时下载文件。
        """

        baseline = max(0, int(baseline_bytes or 0))
        stop = threading.Event()
        last: list[tuple[int, int]] = [(-1, -1)]
        meter = _TransferRateMeter()
        last_speed: list[float | None] = [None]

        def poll() -> None:
            while not stop.wait(interval):
                usage = self._directory_usage(directory, path_filter)
                if usage == last[0]:
                    continue
                last[0] = usage
                size, files = usage
                size = max(0, size - baseline)
                speed, eta = meter.sample(size, total_bytes)
                last_speed[0] = speed
                progress(
                    self._directory_progress_event(
                        step=step,
                        label=label,
                        size=size,
                        files=files,
                        total_bytes=total_bytes,
                        bytes_per_second=speed,
                        eta_seconds=eta,
                    )
                )

        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)
        size, files = self._directory_usage(directory, path_filter)
        size = max(0, size - baseline)
        progress(
            InstallProgress(
                step,
                f"{label}完成: {self._format_bytes(size)}（{files} 个文件）",
                1.0 if total_bytes else None,
                transferred_bytes=size,
                total_bytes=total_bytes,
                bytes_per_second=last_speed[0],
                eta_seconds=0.0 if total_bytes else None,
            )
        )

    def _directory_progress_event(
        self,
        *,
        step: str,
        label: str,
        size: int,
        files: int,
        total_bytes: int | None = None,
        bytes_per_second: float | None = None,
        eta_seconds: float | None = None,
    ) -> InstallProgress:
        """构造目录体积进度事件；已知总量时同时给出 fraction。"""

        if total_bytes and total_bytes > 0:
            # 轮询目录体积时可能包含 .cache 临时分片或重试残留，避免展示出“已写入 > 总量”
            shown_size = min(size, total_bytes)
            fraction = min(shown_size / total_bytes, 0.99)
            return InstallProgress(
                step,
                f"{label} 已写入 {self._format_bytes(shown_size)}/{self._format_bytes(total_bytes)}"
                f"（{fraction * 100:.0f}%）",
                fraction,
                transferred_bytes=shown_size,
                total_bytes=total_bytes,
                bytes_per_second=bytes_per_second,
                eta_seconds=eta_seconds,
            )
        return InstallProgress(
            step,
            f"{label} 已写入 {self._format_bytes(size)}（{files} 个文件）",
            transferred_bytes=size,
            bytes_per_second=bytes_per_second,
            eta_seconds=eta_seconds,
        )

    def _download_url_zip_extract(self, resource: dict, progress: ProgressCallback) -> None:
        target = self._safe_path(resource["target"])
        marker = (target / resource["marker"]).resolve()
        try:
            marker.relative_to(target.resolve())
        except ValueError as exc:
            raise ModelInstallError(f"压缩包资源标记越过目标目录: {resource['marker']}") from exc
        if marker.exists() and (not marker.is_file() or marker.stat().st_size > 0):
            progress(InstallProgress("weights", f"官方压缩资源已存在，跳过: {marker}"))
            return

        cache_path = self._safe_path(resource["cache_path"])
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        partial_path = cache_path.with_name(f".{cache_path.name}.part")
        cache_invalid = cache_path.is_file() and cache_path.stat().st_size > 0 and not zipfile.is_zipfile(cache_path)
        if cache_invalid:
            # 缓存被截断/损坏（例如拷贝中断）时删除后重新下载，避免永久卡在解压失败
            progress(InstallProgress("weights", f"压缩资源缓存损坏，重新下载: {cache_path.name}"))
            cache_path.unlink(missing_ok=True)
        if not cache_path.is_file() or cache_path.stat().st_size == 0:
            progress(InstallProgress("weights", f"下载官方压缩资源: {resource['url']}"))
            try:
                self._download_file_to_path(
                    resource["url"],
                    partial_path,
                    progress,
                    label="下载官方压缩资源",
                )
            except ModelInstallCancelledError:
                partial_path.unlink(missing_ok=True)
                raise
            except Exception as exc:
                partial_path.unlink(missing_ok=True)
                raise ModelInstallError(f"下载官方压缩资源失败: {resource['url']}: {exc}") from exc
            partial_path.replace(cache_path)

        target.mkdir(parents=True, exist_ok=True)
        progress(InstallProgress("weights", f"解压官方资源到: {target}"))
        try:
            with zipfile.ZipFile(cache_path) as archive:
                target_root = target.resolve()
                for member in archive.infolist():
                    member_path = (target / member.filename).resolve()
                    try:
                        member_path.relative_to(target_root)
                    except ValueError as exc:
                        raise ModelInstallError(f"压缩包条目越过目标目录: {member.filename}") from exc
                archive.extractall(target)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ModelInstallError(f"解压官方压缩资源失败: {cache_path}: {exc}") from exc
        if not marker.exists() or (marker.is_file() and marker.stat().st_size == 0):
            raise ModelInstallError(f"官方压缩资源解压后缺少预期内容: {marker}")

    def _download_ffmpeg_shared_zip(self, resource: dict, progress: ProgressCallback) -> None:
        target = self._safe_path(resource["target"])
        required_files = ("ffmpeg.exe", "ffprobe.exe")
        if all((target / filename).is_file() for filename in required_files) and any(target.glob("avcodec-*.dll")):
            progress(InstallProgress("weights", f"FFmpeg shared runtime 已存在，跳过: {target}"))
            return

        cache_path = self._safe_path(resource["cache_path"])
        expected_sha256 = resource["sha256"].lower()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if not cache_path.is_file() or self._sha256(cache_path) != expected_sha256:
            partial_path = cache_path.with_name(f".{cache_path.name}.part")
            progress(InstallProgress("weights", "下载并校验 FFmpeg Windows shared runtime"))
            try:
                self._download_file_to_path(
                    resource["url"],
                    partial_path,
                    progress,
                    label="下载 FFmpeg shared runtime",
                )
            except ModelInstallCancelledError:
                partial_path.unlink(missing_ok=True)
                raise
            except Exception as exc:
                partial_path.unlink(missing_ok=True)
                raise ModelInstallError(f"下载 FFmpeg shared runtime 失败: {resource['url']}: {exc}") from exc
            if self._sha256(partial_path) != expected_sha256:
                partial_path.unlink(missing_ok=True)
                raise ModelInstallError("FFmpeg shared runtime SHA-256 校验失败")
            partial_path.replace(cache_path)

        staging_dir = Path(tempfile.mkdtemp(prefix=".ffmpeg.install-", dir=target.parent))
        try:
            with zipfile.ZipFile(cache_path) as archive:
                archive.extractall(staging_dir)
            package_root = next(staging_dir.glob(resource["package_glob"]), None)
            if package_root is None:
                raise ModelInstallError("FFmpeg 压缩包不包含预期的 Windows shared runtime")
            bin_dir = package_root / "bin"
            if not all((bin_dir / filename).is_file() for filename in required_files) or not any(bin_dir.glob("avcodec-*.dll")):
                raise ModelInstallError("FFmpeg shared runtime 缺少命令行程序或 avcodec DLL")
            if target.exists():
                _remove_tree(target)
            bin_dir.replace(target)
            progress(InstallProgress("weights", f"FFmpeg shared runtime 已安装: {target}"))
        finally:
            _remove_tree(staging_dir)

    @staticmethod
    def _sha256(path: Path) -> str:
        import hashlib

        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _hf_module(self):
        try:
            from huggingface_hub import hf_hub_download, snapshot_download
        except ImportError as exc:
            raise ModelInstallError(
                "当前模型需要 Hugging Face 下载工具，但模型服务环境中没有 huggingface_hub。"
                "请先按 BoboGenServer 的安装流程准备内部服务环境。"
            ) from exc
        return hf_hub_download, snapshot_download

    def _hf_source_kwargs(self) -> dict[str, str]:
        kwargs: dict[str, str] = {}
        # 受限（gated）仓库需要携带 HF Token 鉴权；走 hf-mirror 会在重定向到
        # huggingface.co 时剥离 Authorization 请求头导致 401，因此带 token 时直连官方源。
        if (
            self._source_config.modelscope_enabled
            and self._source_config.hf_endpoint
            and not self._hf_token
        ):
            kwargs["endpoint"] = self._source_config.hf_endpoint
        if self._hf_token:
            kwargs["token"] = self._hf_token
        return kwargs

    def _hf_source_label(self) -> str:
        """返回当前权重源的展示文案，开启镜像加速时明确显示命中镜像。"""

        endpoint = self._hf_source_kwargs().get("endpoint")
        if endpoint:
            return f"从 Hugging Face 镜像（{endpoint}）下载"
        return "从 Hugging Face 下载"

    @staticmethod
    def _matches_resource_patterns(path: str, resource: Mapping) -> bool:
        """与 huggingface_hub 的 allow_patterns / ignore_patterns 语义保持一致。"""

        allow_patterns = resource.get("allow_patterns")
        if allow_patterns and not any(
            fnmatch.fnmatch(path, str(pattern)) for pattern in allow_patterns
        ):
            return False
        ignore_patterns = resource.get("ignore_patterns")
        if ignore_patterns and any(
            fnmatch.fnmatch(path, str(pattern)) for pattern in ignore_patterns
        ):
            return False
        return True

    @staticmethod
    def _apply_pattern_kwargs(kwargs: dict, resource: Mapping) -> None:
        """把清单里的文件过滤规则透传给 huggingface_hub。"""

        allow_patterns = resource.get("allow_patterns")
        if allow_patterns:
            # 只取需要的文件，避免把整仓库（含训练权重）都拉下来
            kwargs["allow_patterns"] = list(allow_patterns)
        ignore_patterns = resource.get("ignore_patterns")
        if ignore_patterns:
            kwargs["ignore_patterns"] = list(ignore_patterns)

    def _hf_repo_total_bytes(self, resource: dict) -> int | None:
        """查询仓库（按 allow/ignore_patterns 过滤后）的字节总量，供目录进度换算百分比。

        查询失败（网络、权限、旧版 huggingface_hub）时返回 None，调用方退回
        无百分比的口径，保证进度增强不会阻断安装。
        """

        try:
            from huggingface_hub import HfApi
        except ImportError:
            return None

        try:
            api = HfApi(**self._hf_source_kwargs())
            entries = api.list_repo_tree(
                repo_id=resource["repo_id"],
                revision=resource.get("revision"),
                recursive=True,
            )
            total = 0
            for entry in entries or []:
                size = getattr(entry, "size", None)
                path = getattr(entry, "path", None)
                if not isinstance(size, int) or size < 0:
                    continue
                if isinstance(path, str) and not self._matches_resource_patterns(path, resource):
                    continue
                total += size
        except Exception:  # 网络、权限或旧版 huggingface_hub 都退回无百分比口径
            return None
        return total or None

    def _download_hf_snapshot_local(self, resource: dict, progress: ProgressCallback) -> None:
        _, snapshot_download = self._hf_module()
        target = self._safe_path(resource["target"])
        target.mkdir(parents=True, exist_ok=True)
        source_label = self._hf_source_label()
        progress(InstallProgress("weights", f"{source_label} {resource['repo_id']} 到受管目录"))
        kwargs = {
            "repo_id": resource["repo_id"],
            "local_dir": str(target),
        }
        if resource.get("revision"):
            kwargs["revision"] = resource["revision"]
        self._apply_pattern_kwargs(kwargs, resource)
        kwargs.update(self._hf_source_kwargs())

        def local_path_filter(relative_path: str) -> bool:
            # 排除 huggingface_hub 的 .cache 临时下载文件与别的资源文件
            if ".cache" in relative_path.split("/"):
                return False
            return self._matches_resource_patterns(relative_path, resource)

        with self._directory_progress(
            progress,
            label=f"{source_label} {resource['repo_id']}",
            step="weights",
            directory=target,
            total_bytes=self._hf_repo_total_bytes(resource),
            path_filter=local_path_filter,
        ):
            snapshot_download(**kwargs)

    def _download_hf_snapshot_cache(self, resource: dict, progress: ProgressCallback) -> None:
        _, snapshot_download = self._hf_module()
        cache_dir = self._safe_path(resource["cache_dir"])
        cache_dir.mkdir(parents=True, exist_ok=True)
        endpoint = self._hf_source_kwargs().get("endpoint")
        cache_label = (
            f"从 Hugging Face 镜像（{endpoint}）写入缓存"
            if endpoint
            else "写入 Hugging Face 缓存"
        )
        progress(InstallProgress("weights", f"{cache_label} {resource['repo_id']}"))
        kwargs = {
            "repo_id": resource["repo_id"],
            "cache_dir": str(cache_dir),
        }
        if resource.get("revision"):
            kwargs["revision"] = resource["revision"]
        self._apply_pattern_kwargs(kwargs, resource)
        kwargs.update(self._hf_source_kwargs())
        # 只统计当前仓库的缓存子树：cache_dir 可能被多个模型共享，
        # 统计整个 cache_dir 会把别的模型已写入的体积算进来（R-31）
        repo_cache_dir = cache_dir / f"models--{resource['repo_id'].replace('/', '--')}"
        with self._directory_progress(
            progress,
            label=f"{cache_label} {resource['repo_id']}",
            step="weights",
            directory=repo_cache_dir,
            total_bytes=self._hf_repo_total_bytes(resource),
        ):
            snapshot_download(**kwargs)
        self._write_hf_main_ref(cache_dir, resource["repo_id"], resource.get("revision"))

    @staticmethod
    def _write_hf_main_ref(cache_dir: Path, repo_id: str, revision: str | None) -> None:
        """写入 refs/main，让运行期能离线解析默认分支。

        清单锁定的是 commit，huggingface_hub 只会写 snapshots/<commit>、不写 ref；
        而运行期（transformers/huggingface_hub）请求的是默认分支 main。缺少 ref
        时会联网重新解析并下载新版本，所以这里补一个指向锁定版本的 refs/main。
        """

        if not revision or len(revision) != 40 or not all(c in "0123456789abcdef" for c in revision):
            return
        refs_dir = cache_dir / f"models--{repo_id.replace('/', '--')}" / "refs"
        refs_dir.mkdir(parents=True, exist_ok=True)
        (refs_dir / "main").write_text(revision, encoding="utf-8")

    # ------------------------------------------------------------------
    # ModelScope 直连下载
    #
    # 「镜像加速」开关打开且有等价 ModelScope 仓库时，权重直接从国内源下载
    # （实测 9.6~10.5 MB/s），而不是走只有 0.084 MB/s 的 hf-mirror。
    # 落盘布局必须与 huggingface_hub 完全一致，provider 运行期零改动即可命中。
    # ------------------------------------------------------------------

    def _modelscope_mapping(self, resource: Mapping) -> dict | None:
        """返回可用的 ModelScope 映射；modelscope_enabled 关闭或无映射时返回 None。

        modelscope_enabled 关闭代表用户要求直连官方源，此时必须完全保持原有 HF
        行为，不能因为清单里带了 modelscope 字段就改源。
        """

        if not getattr(self._source_config, "modelscope_enabled", False):
            return None
        mapping = resource.get("modelscope")
        if not isinstance(mapping, Mapping):
            return None
        repo_id = mapping.get("repo_id")
        if not isinstance(repo_id, str) or not repo_id.strip():
            return None
        resolved = dict(mapping)
        resolved["repo_id"] = repo_id.strip()
        revision = mapping.get("revision")
        resolved["revision"] = (
            revision.strip() if isinstance(revision, str) and revision.strip() else "master"
        )
        return resolved

    def _modelscope_base_url(self) -> str:
        """返回 https://<domain>，容忍配置里缺少 scheme、带尾斜杠或空格。"""

        domain = ""
        if getattr(self._source_config, "modelscope_enabled", False):
            domain = str(getattr(self._source_config, "modelscope_domain", "") or "").strip()
        if not domain:
            domain = str(os.environ.get("MODELSCOPE_DOMAIN") or "").strip()
        if not domain:
            domain = MODELSCOPE_DEFAULT_HOST
        domain = domain.split("://", 1)[-1].strip().strip("/")
        return f"https://{domain}" if domain else f"https://{MODELSCOPE_DEFAULT_HOST}"

    def _modelscope_open(self, request, timeout: float = 60.0):
        """发一个 ModelScope 请求；单独抽成方法便于测试替换网络层。"""

        from urllib.request import urlopen

        return urlopen(request, timeout=timeout)

    @staticmethod
    def _is_safe_repo_path(path: str) -> bool:
        """仓库内路径必须是相对路径，且不能靠 .. 逃出受管目录。"""

        if not path or path.startswith("/") or "\\" in path or ":" in path:
            return False
        return all(part not in {"", ".", ".."} for part in path.split("/"))

    def _modelscope_repo_files(self, repo_id: str, revision: str) -> list[tuple[str, int]]:
        """列出仓库里的 blob 文件（Path, Size），目录条目与非法路径直接跳过。"""

        from urllib.parse import quote
        from urllib.request import Request

        url = (
            f"{self._modelscope_base_url()}/api/v1/models/{quote(repo_id, safe='/')}"
            f"/repo/files?Revision={quote(revision)}&Recursive=true"
        )
        request = Request(url, headers={"User-Agent": "BoboGenServer/1.0"})
        with self._modelscope_open(request, timeout=60.0) as response:
            payload = json.loads(response.read().decode("utf-8"))
        data = payload.get("Data") if isinstance(payload, dict) else None
        entries = data.get("Files") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            # 仓库不存在时接口返回的也是非预期结构，统一交给上层回退
            raise ModelInstallError(f"ModelScope 文件列表格式异常: {repo_id}")
        files: list[tuple[str, int]] = []
        for entry in entries:
            if not isinstance(entry, Mapping) or entry.get("Type") != "blob":
                continue
            path = entry.get("Path")
            if not isinstance(path, str) or not self._is_safe_repo_path(path):
                continue
            try:
                size = int(entry.get("Size") or 0)
            except (TypeError, ValueError):
                size = 0
            files.append((path, max(0, size)))
        if not files:
            raise ModelInstallError(f"ModelScope 仓库没有可下载的文件: {repo_id}")
        return files

    def _modelscope_snapshot_root(self, resource: Mapping) -> Path:
        """按原 kind 计算落盘根目录，与 HF 路径的磁盘布局保持一致。"""

        if resource.get("kind") == "hf_snapshot_local":
            return self._safe_path(resource["target"])
        cache_dir = self._safe_path(resource["cache_dir"])
        # 目录名用清单锁定的 HF revision（commit），与 refs/main、运行期
        # snapshot 路径一致；没有锁 commit 时退回 main（此时不写 refs/main）
        revision = str(resource.get("revision") or "main")
        repo_dir = cache_dir / f"models--{str(resource['repo_id']).replace('/', '--')}"
        return repo_dir / "snapshots" / revision

    def _modelscope_progress_event(
        self,
        label: str,
        received: int,
        total: int | None,
        *,
        bytes_per_second: float | None = None,
        eta_seconds: float | None = None,
    ) -> InstallProgress:
        """构造 ModelScope 阶段的中文进度事件（带百分比、速度与剩余时间）。"""

        message = f"{label} 已写入 {self._format_bytes(received)}"
        fraction: float | None = None
        if total:
            fraction = min(1.0, max(0.0, received / total))
            message += f"/{self._format_bytes(total)}（{fraction:.0%}）"
        return InstallProgress(
            "weights",
            message,
            fraction,
            transferred_bytes=received,
            total_bytes=total,
            bytes_per_second=bytes_per_second,
            eta_seconds=eta_seconds,
        )

    @staticmethod
    def _content_range_start(response) -> int | None:
        """从响应的 Content-Range 头解析续传起点，没有该头时返回 None。

        ModelScope 对 git 小文件按 Range 返回 200 + Content-Range，对 LFS
        大文件返回 206，所以不能只看状态码判断服务器是否真的续传。
        """

        headers = getattr(response, "headers", None)
        if headers is None:
            return None
        try:
            value = headers.get("Content-Range")
        except AttributeError:
            return None
        if not value:
            return None
        match = re.match(r"bytes\s+(\d+)-", str(value))
        return int(match.group(1)) if match else None

    def _download_modelscope_file(
        self,
        url: str,
        part: Path,
        size: int,
        resume_from: int,
        on_progress: Callable[[int], None],
    ) -> int:
        """下载单个文件到 .part，返回已落盘字节数（含续传前缀）。

        已存在 .part 时用 Range 续传；服务器不支持 Range（返回 200 整文件）
        时从头覆盖写。网络错误/断流/大小不符都重试，重试时重新按 .part 大小
        续传，避免每次都从 0 开始。
        """

        from urllib.request import Request

        written = resume_from
        last_error: BaseException | None = None
        for attempt in range(1, MODELSCOPE_DOWNLOAD_ATTEMPTS + 1):
            try:
                headers = {"User-Agent": "BoboGenServer/1.0"}
                if written:
                    headers["Range"] = f"bytes={written}-"
                request = Request(url, headers=headers)
                with self._modelscope_open(request, timeout=120.0) as response:
                    status = getattr(response, "status", 200) or 200
                    if written:
                        # 真正的续传要求服务器从我们请求的偏移开始返回：
                        # 206 + Content-Range（LFS）或 200 + Content-Range（git 小文件）
                        start = self._content_range_start(response)
                        resume_ok = start == written if start is not None else status == 206
                    else:
                        resume_ok = False
                    if written and not resume_ok:
                        # 服务器忽略了 Range（或起点不符），只能整文件重写
                        written = 0
                    mode = "ab" if written else "wb"
                    with part.open(mode) as output:
                        while True:
                            self._check_cancelled()
                            chunk = response.read(MODELSCOPE_DOWNLOAD_CHUNK_SIZE)
                            if not chunk:
                                break
                            output.write(chunk)
                            written += len(chunk)
                            on_progress(written)
                if size and written != size:
                    raise ModelInstallError(
                        f"ModelScope 文件大小与清单不一致: {part.name}（{written}/{size}）"
                    )
                return written
            except ModelInstallCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 网络层异常种类多，统一重试
                self._check_cancelled()
                last_error = exc
                written = part.stat().st_size if part.is_file() else 0
                if attempt >= MODELSCOPE_DOWNLOAD_ATTEMPTS:
                    break
                self._sleep_or_cancel(MODELSCOPE_DOWNLOAD_RETRY_DELAY_SECONDS * attempt)
        raise ModelInstallError(f"ModelScope 文件下载失败: {part.name}: {last_error}") from last_error

    def _download_modelscope_snapshot(self, resource: Mapping, progress: ProgressCallback) -> None:
        """按 HF 布局把 ModelScope 仓库落到受管目录。

        原 kind=hf_snapshot_cache 时写 <cache_dir>/models--<owner>--<name>/
        snapshots/<HF revision>/<path> 并补 refs/main；原 kind=hf_snapshot_local
        时直接写 <target>/<path>。任何异常都抛给 _download_resource，由它提示
        用户后回退原有 HF 路径。
        """

        from urllib.parse import quote

        mapping = self._modelscope_mapping(resource)
        if mapping is None:
            raise ModelInstallError("资源没有配置 ModelScope 映射")
        repo_id = mapping["repo_id"]
        revision = mapping["revision"]
        label = f"从 ModelScope 下载 {repo_id}"
        progress(InstallProgress("weights", f"{label}（正在读取文件列表）"))
        files = self._modelscope_repo_files(repo_id, revision)
        # 与 HF 路径语义一致：allow_patterns / ignore_patterns 用 fnmatch 过滤仓库相对路径
        files = [
            (path, size)
            for path, size in files
            if self._matches_resource_patterns(path, resource)
        ]
        if not files:
            raise ModelInstallError(f"ModelScope 仓库没有匹配的文件: {repo_id}")
        root = self._modelscope_snapshot_root(resource)
        total_bytes = sum(size for _, size in files) or None
        progress(self._modelscope_progress_event(label, 0, total_bytes))
        meter = _TransferRateMeter()
        state = {"done": 0, "current": 0}
        last_report = 0.0

        def report(force: bool = False) -> None:
            nonlocal last_report
            now = time.monotonic()
            if not force and now - last_report < 1.0:
                return
            last_report = now
            transferred = state["done"] + state["current"]
            speed, eta = meter.sample(transferred, total_bytes)
            progress(
                self._modelscope_progress_event(
                    label,
                    transferred,
                    total_bytes,
                    bytes_per_second=speed,
                    eta_seconds=eta,
                )
            )

        def on_file_progress(written: int) -> None:
            state["current"] = written
            report()

        for path, size in files:
            self._check_cancelled()
            destination = root.joinpath(*path.split("/"))
            destination.parent.mkdir(parents=True, exist_ok=True)
            if size and destination.is_file() and destination.stat().st_size == size:
                # 已完成（上次中断前落盘/其它资源已下过），直接跳过
                state["done"] += size
                state["current"] = 0
                report()
                continue
            # .part 保留在最终位置旁边：中断后重试或下次安装可直接续传，
            # 也不会被 provider 当成权重文件读取
            part = destination.with_name(destination.name + ".part")
            resume_from = part.stat().st_size if part.is_file() else 0
            if size and resume_from > size:
                part.unlink()
                resume_from = 0
            if size and resume_from == size:
                part.replace(destination)
                state["done"] += size
                state["current"] = 0
                report()
                continue
            url = (
                f"{self._modelscope_base_url()}/models/{quote(repo_id, safe='/')}"
                f"/resolve/{quote(revision)}/{quote(path)}"
            )
            state["current"] = resume_from
            written = self._download_modelscope_file(
                url, part, size, resume_from, on_file_progress
            )
            part.replace(destination)
            state["done"] += written
            state["current"] = 0
            report(True)
        if resource.get("kind") == "hf_snapshot_cache":
            # 与 HF 路径同样补 refs/main，否则运行期仍会联网解析默认分支
            self._write_hf_main_ref(
                self._safe_path(resource["cache_dir"]),
                resource["repo_id"],
                resource.get("revision"),
            )
        progress(
            self._modelscope_progress_event(
                label, state["done"], total_bytes, bytes_per_second=meter.sample(state["done"], total_bytes)[0]
            )
        )

    def _hf_file_sizes(self, resource: dict, sources: list[str]) -> dict[str, int] | None:
        """一次性查询待下载文件的真实字节数，供整体进度换算。

        hf_hub_download 的 tqdm 只反映单个文件的进度，多文件权重下载时直接
        用它会让 UI 把单文件进度误当成整体进度。 这里通过 get_paths_info 拿到
        每个文件的真实大小；任一文件缺大小或查询失败时返回 None，调用方退回
        逐文件进度，保证进度增强不会阻断安装。
        """

        try:
            from huggingface_hub import HfApi
        except ImportError:
            return None
        try:
            api = HfApi(**self._hf_source_kwargs())
            infos = api.get_paths_info(
                repo_id=resource["repo_id"],
                paths=list(sources),
                revision=resource.get("revision"),
            )
        except Exception:  # 网络、权限或旧版 huggingface_hub 都退回逐文件进度
            return None
        sizes: dict[str, int] = {}
        for info in infos or []:
            path = getattr(info, "path", None)
            size = getattr(info, "size", None)
            if isinstance(path, str) and isinstance(size, int) and size >= 0:
                sizes[path] = size
        if any(source not in sizes for source in sources):
            return None
        return sizes

    def _hf_files_progress_event(
        self,
        done_bytes: int,
        total_bytes: int,
        file_index: int,
        file_count: int,
        *,
        bytes_per_second: float | None = None,
        eta_seconds: float | None = None,
    ) -> InstallProgress:
        """构造多文件权重下载的整体进度事件（fraction 为整体字节占比）。"""

        fraction = 0.0
        if total_bytes > 0:
            fraction = min(1.0, max(0.0, done_bytes / total_bytes))
        return InstallProgress(
            "weights",
            f"下载权重 {fraction:.0%}（{self._format_bytes(done_bytes)}"
            f" / {self._format_bytes(total_bytes)}，文件 {file_index}/{file_count}）",
            fraction,
            transferred_bytes=done_bytes,
            total_bytes=total_bytes,
            bytes_per_second=bytes_per_second,
            eta_seconds=eta_seconds,
        )

    def _download_hf_files(self, resource: dict, progress: ProgressCallback) -> None:
        hf_hub_download, _ = self._hf_module()
        cache_dir = self._safe_path("runtime/model-download-cache")
        cache_dir.mkdir(parents=True, exist_ok=True)
        files = resource["files"]
        pending: list[tuple[int, dict]] = []
        for index, item in enumerate(files, start=1):
            if is_resource_path_ready(self.repo_root, item["target"]):
                progress(
                    InstallProgress(
                        "weights",
                        f"文件已存在，跳过 {index}/{len(files)}: {Path(item['target']).name}",
                    )
                )
                continue
            pending.append((index, item))
        if not pending:
            return

        sizes = self._hf_file_sizes(resource, [item["source"] for _, item in pending])
        total_bytes = sum(sizes[item["source"]] for _, item in pending) if sizes else 0
        if total_bytes <= 0:
            # 拿不到文件大小时保持旧的逐文件进度，但文案仍带“文件 i/n”
            sizes = None
        completed_bytes = 0
        meter = _TransferRateMeter()
        for index, item in pending:
            target = self._safe_path(item["target"])
            target.parent.mkdir(parents=True, exist_ok=True)
            label = f"下载文件 {index}/{len(files)}: {item['source']}"
            download_kwargs = {
                "repo_id": resource["repo_id"],
                "filename": item["source"],
                "cache_dir": str(cache_dir),
            }
            if resource.get("revision"):
                download_kwargs["revision"] = resource["revision"]
            download_kwargs.update(self._hf_source_kwargs())
            if sizes is not None:
                speed, eta = meter.sample(completed_bytes, total_bytes)
                progress(
                    self._hf_files_progress_event(
                        completed_bytes,
                        total_bytes,
                        index,
                        len(files),
                        bytes_per_second=speed,
                        eta_seconds=eta,
                    )
                )
                download_kwargs.update(
                    self._hf_tqdm_kwargs(
                        hf_hub_download,
                        progress,
                        label,
                        completed_bytes=completed_bytes,
                        total_bytes=total_bytes,
                        file_index=index,
                        file_count=len(files),
                        meter=meter,
                    )
                )
            else:
                progress(InstallProgress("weights", label))
                download_kwargs.update(
                    self._hf_tqdm_kwargs(hf_hub_download, progress, label, meter=meter)
                )
            cached_path = Path(hf_hub_download(**download_kwargs))
            partial_path = target.with_name(f".{target.name}.part")
            shutil.copyfile(cached_path, partial_path)
            partial_path.replace(target)
            if sizes is not None:
                completed_bytes += sizes[item["source"]]
        if sizes is not None:
            # tqdm 收尾回调不一定触发，这里补一次 100% 事件
            speed, _ = meter.sample(total_bytes, total_bytes)
            progress(
                self._hf_files_progress_event(
                    total_bytes,
                    total_bytes,
                    pending[-1][0],
                    len(files),
                    bytes_per_second=speed,
                    eta_seconds=0.0,
                )
            )

    def _hf_tqdm_kwargs(
        self,
        hf_hub_download: Callable,
        progress: ProgressCallback,
        label: str,
        *,
        completed_bytes: int = 0,
        total_bytes: int | None = None,
        file_index: int | None = None,
        file_count: int | None = None,
        meter: _TransferRateMeter | None = None,
    ) -> dict:
        """给 hf_hub_download 注入字节级进度回调（旧版不支持时返回空字典）。

        传入 total_bytes 时按“已完成文件字节 + 当前文件字节”换算整体 fraction，
        避免多文件下载时把单文件进度误当成整体进度。
        """

        try:
            from tqdm.auto import tqdm
        except ImportError:
            return {}
        try:
            parameters = inspect.signature(hf_hub_download).parameters
        except (TypeError, ValueError):
            return {}
        if "tqdm_class" not in parameters:
            return {}

        installer = self
        last_report = {"at": 0.0}

        class InstallTqdm(tqdm):  # type: ignore[misc]
            def update(self, n: int = 1) -> None:
                super().update(n)
                total = self.total
                if not total:
                    return
                if total_bytes is not None and file_index is not None and file_count is not None:
                    done = completed_bytes + min(int(self.n), int(total))
                    speed, eta = meter.sample(done, total_bytes) if meter else (None, None)
                    event = installer._hf_files_progress_event(
                        done,
                        total_bytes,
                        file_index,
                        file_count,
                        bytes_per_second=speed,
                        eta_seconds=eta,
                    )
                else:
                    fraction = min(1.0, max(0.0, self.n / total))
                    speed, eta = (
                        meter.sample(int(self.n), int(total)) if meter else (None, None)
                    )
                    event = InstallProgress(
                        "weights",
                        f"{label} {fraction:.0%}"
                        f"（{installer._format_bytes(int(self.n))}"
                        f" / {installer._format_bytes(int(total))}）",
                        fraction,
                        transferred_bytes=int(self.n),
                        total_bytes=int(total),
                        bytes_per_second=speed,
                        eta_seconds=eta,
                    )
                now = time.monotonic()
                if event.fraction is not None and event.fraction < 1.0 and now - last_report["at"] < 2.0:
                    return
                last_report["at"] = now
                progress(event)

        return {"tqdm_class": InstallTqdm}

    def _modelscope_repo_total_bytes(self, resource: dict) -> int | None:
        """尽力查询 ModelScope 仓库总字节数，用于缓存写入进度估算（R-34）。

        查询失败（离线、接口变更、旧版域名）时返回 None，调用方退回“只报已写入量”，
        绝不阻断下载。
        """

        model_id = str(resource.get("model_id") or "").strip()
        if not model_id:
            return None
        revision = str(resource.get("revision") or "master")
        domain = ""
        if self._source_config.modelscope_enabled and self._source_config.modelscope_domain:
            domain = str(self._source_config.modelscope_domain).strip()
        if not domain:
            domain = str(os.environ.get("MODELSCOPE_DOMAIN") or "").strip()
        if not domain:
            domain = "www.modelscope.cn"
        domain = domain.split("://", 1)[-1].strip("/")
        if not domain:
            return None
        try:
            from urllib.parse import quote
            from urllib.request import urlopen

            url = (
                f"https://{domain}/api/v1/models/{model_id}/repo/files"
                f"?Revision={quote(revision)}&Recursive=true"
            )
            with urlopen(url, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:  # 取不到总量只影响进度展示，不能阻断安装
            LOGGER.debug("获取 ModelScope 仓库总字节失败: %s", model_id, exc_info=True)
            return None
        data = payload.get("Data") if isinstance(payload, dict) else None
        entries = data.get("Files") if isinstance(data, dict) else None
        total = 0
        for entry in entries or []:
            if not isinstance(entry, dict) or entry.get("Type") != "blob":
                continue
            try:
                size = int(entry.get("Size") or 0)
            except (TypeError, ValueError):
                continue
            if size > 0:
                total += size
        return total or None

    def _download_modelscope_cache(self, resource: dict, progress: ProgressCallback) -> None:
        try:
            from modelscope import snapshot_download
        except ImportError as exc:
            raise ModelInstallError(
                "CAM++ 需要 ModelScope 下载工具；当前内部 Python 环境没有 modelscope。"
                "请先安装 speaker-diarization-service 的专属环境后再下载。"
            ) from exc
        cache_dir = self._safe_path(resource["cache_dir"])
        cache_dir.mkdir(parents=True, exist_ok=True)
        # 缓存目录被多个 ModelScope 仓库共享：只有基线之后的增量才算本次进度
        baseline_bytes = self._directory_usage(cache_dir)[0]
        total_bytes = self._modelscope_repo_total_bytes(resource)
        progress(InstallProgress("weights", f"写入 ModelScope 缓存 {resource['model_id']}"))
        kwargs = {
            "revision": resource.get("revision"),
            "cache_dir": str(cache_dir),
        }
        with self._directory_progress(
            progress,
            label=f"写入 ModelScope 缓存 {resource['model_id']}",
            step="weights",
            directory=cache_dir,
            total_bytes=total_bytes,
            baseline_bytes=baseline_bytes,
        ):
            if self._source_config.modelscope_enabled and self._source_config.modelscope_domain:
                # ModelScope's SDK reads MODELSCOPE_DOMAIN when resolving its
                # endpoint; unlike huggingface_hub it does not expose an endpoint
                # keyword in the supported versions.
                previous_domain = os.environ.get("MODELSCOPE_DOMAIN")
                os.environ["MODELSCOPE_DOMAIN"] = self._source_config.modelscope_domain
                try:
                    local_path = Path(snapshot_download(resource["model_id"], **kwargs))
                finally:
                    if previous_domain is None:
                        os.environ.pop("MODELSCOPE_DOMAIN", None)
                    else:
                        os.environ["MODELSCOPE_DOMAIN"] = previous_domain
            else:
                local_path = Path(snapshot_download(resource["model_id"], **kwargs))
        # 不同 ModelScope 版本的缓存布局不同（旧版 models/<owner>/<name>，
        # 新版 models/<owner>--<name>/snapshots/<revision>），因此直接校验
        # 下载返回的本地快照目录，避免把某个版本的布局写死在清单里
        if not local_path.is_dir() or not any(local_path.iterdir()):
            raise ModelInstallError(f"ModelScope 下载后目录为空: {resource['model_id']}")

    def _run_command(
        self,
        args: list[str],
        cwd: Path,
        progress: ProgressCallback,
        env: dict[str, str] | None = None,
    ) -> None:
        self._check_cancelled()
        try:
            process = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            raise ModelInstallError(f"无法执行安装命令 {args[0]}: {exc}") from exc

        if not self._cancel.register(process):
            if process.stdout is not None:
                process.stdout.close()
            raise ModelInstallCancelledError("已取消安装")
        return_code: int | None = None
        try:
            assert process.stdout is not None
            for line in process.stdout:
                if self._cancel.is_set():
                    raise ModelInstallCancelledError("已取消安装")
                line = line.rstrip()
                if line:
                    progress(InstallProgress("command", line))
            return_code = process.wait()
        finally:
            self._cancel.unregister(process)
            if process.poll() is None:
                self._terminate_process(process)
            if process.stdout is not None:
                process.stdout.close()
        if self._cancel.is_set():
            raise ModelInstallCancelledError("已取消安装")
        if return_code != 0:
            raise ModelInstallError(f"安装命令失败（退出码 {return_code}）: {' '.join(args)}")


class ModelInstallCancelledError(RuntimeError):
    """用户主动取消模型资源安装任务时抛出。"""


class ModelInstallManager:
    """Serialize model resource jobs and expose JSON-safe job snapshots."""

    def __init__(
        self,
        repo_root: Path,
        catalog: Iterable[dict],
        log_path: Path | None = None,
        source_config_store: ModelSourceConfigStore | None = None,
        huggingface_token_store: HuggingFaceTokenStore | None = None,
        prefetch: Callable[[str], Awaitable[None]] | None = None,
    ):
        self._catalog = {model["id"]: model for model in catalog}
        self._installer = ModelInstaller(repo_root)
        self._log_path = log_path
        self._source_config_store = source_config_store
        self._huggingface_token_store = huggingface_token_store
        self._prefetch = prefetch
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.RLock()
        # 安装作业串行执行：同一时间只跑一个，其余按 FIFO 排队（R-09）
        self._condition = threading.Condition(self._lock)
        self._queue: deque[tuple[str, str | None, asyncio.AbstractEventLoop | None]] = deque()
        self._worker: threading.Thread | None = None
        self._jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._active_job_id: str | None = None
        self._cancelled_jobs: set[str] = set()
        self._active_cancel: _InstallCancellation | None = None
        self._active_done: threading.Event | None = None
        self._shutting_down = False

    def start(
        self,
        model_id: str,
        operation: str,
        mirror: str | None = None,
        source_config: ModelSourceConfig | Mapping[str, object] | None = None,
        main_loop: asyncio.AbstractEventLoop | None = None,
    ) -> dict:
        if operation not in {"download", "repair"}:
            raise ModelInstallError(f"不支持的资源操作: {operation}")
        if model_id not in self._catalog:
            raise KeyError(model_id)

        if mirror is not None:
            source_config = ModelInstaller._resolve_source_config(mirror, None)
        elif source_config is None and self._source_config_store is not None:
            source_config = self._source_config_store.get()
        elif source_config is None:
            source_config = ModelSourceConfig()
        elif not isinstance(source_config, ModelSourceConfig):
            source_config = ModelInstaller._resolve_source_config(None, source_config)

        # 镜像站点直连：安装器自身在 gateway 进程内用 huggingface_hub 下载权重。
        # 只有在确实存在镜像端点时才处理；pip 镜像的直连名单在
        # _install_dependencies 内单独注入到 pip 子进程环境，不改动这里的进程环境。
        if source_config.has_mirror_endpoints:
            apply_mirror_no_proxy(source_config.hf_endpoint, source_config.modelscope_domain)

        hf_token = None
        if self._huggingface_token_store is not None and requires_huggingface_token(model_id):
            hf_token = self._huggingface_token_store.get()

        with self._lock:
            if self._shutting_down:
                raise ModelInstallError("服务正在关闭，无法开始新的安装任务")
            job_id = f"model-{uuid.uuid4().hex[:12]}"
            now = _utc_now()
            job = {
                "id": job_id,
                "model_id": model_id,
                "operation": operation,
                "mirror": mirror,
                "source_config": source_config.to_dict(),
                "state": "queued",
                "step": "queued",
                "message": "已排队，等待开始",
                # 客户端按 progress.fraction 画进度条；None 表示该阶段无法估算
                "progress": _progress_snapshot(None, "已排队，等待开始"),
                "logs": [],
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "error": None,
            }
            self._jobs[job_id] = job
            self._order.append(job_id)
            self._queue.append((job_id, hf_token, main_loop))
            self._start_worker_locked()
            # worker 空闲时阻塞在 Condition.wait() 上：入队后必须唤醒它，
            # 否则第一个任务结束后新任务会一直卡在 queued（R-39）。
            self._condition.notify()
            self._trim_jobs()

        return self.get(job_id)  # type: ignore[return-value]

    def _start_worker_locked(self) -> None:
        """确保后台 worker 在运行（首次入队或线程异常退出后重启）。"""

        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="model-install-worker",
            daemon=True,
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        """FIFO 串行消费安装作业：取出一个、跑完、再取下一个。"""

        while True:
            with self._condition:
                while not self._queue and not self._shutting_down:
                    self._condition.wait()
                if not self._queue:
                    return
                job_id, hf_token, main_loop = self._queue.popleft()
                self._active_job_id = job_id
                self._loop = main_loop
                self._active_cancel = _InstallCancellation()
                self._active_done = threading.Event()
                # 出队即视为开始执行，避免快照里出现 queued 却查不到排队位次的空档
                self._update(
                    job_id,
                    state="running",
                    step="check",
                    started_at=_utc_now(),
                    message="开始处理模型资源",
                    progress=_progress_snapshot(None, "开始处理模型资源"),
                )
            try:
                self._run_job(job_id, hf_token, self._active_cancel)
            except Exception:  # worker 不能因为单个作业异常退出
                LOGGER.exception("模型资源任务队列消费失败: %s", job_id)
            finally:
                with self._condition:
                    if self._active_done is not None:
                        self._active_done.set()
                    if self._active_job_id == job_id:
                        self._active_job_id = None
                    self._loop = None
                    self._active_cancel = None
                    self._active_done = None

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._snapshot(job) if job else None

    def list(self, limit: int = 20) -> list[dict]:
        with self._lock:
            ids = list(reversed(self._order[-limit:]))
            return [self._snapshot(self._jobs[job_id]) for job_id in ids]

    def active_for(self, model_id: str) -> dict | None:
        with self._lock:
            if not self._active_job_id:
                return None
            job = self._jobs[self._active_job_id]
            if job["model_id"] != model_id:
                return None
            return self._snapshot(job)

    def cancel(self, job_id: str) -> dict | None:
        token: _InstallCancellation | None = None
        done_event: threading.Event | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job["state"] in {"succeeded", "failed", "cancelled"}:
                return self._snapshot(job)
            if job["state"] == "queued":
                self._queue = deque(item for item in self._queue if item[0] != job_id)
                self._mark_cancelled_locked(job)
                return self._snapshot(job)
            self._cancelled_jobs.add(job_id)
            job["message"] = "正在取消安装…"
            job["progress"] = _progress_snapshot(
                job.get("progress", {}).get("fraction")
                if isinstance(job.get("progress"), dict)
                else None,
                "正在取消安装…",
            )
            if self._active_job_id == job_id:
                token = self._active_cancel
                done_event = self._active_done
        # 先强杀下载/命令子进程树，再等后台任务收尾。taskkill /T /F 会连同
        # git-remote-https、pip 下载器、Python 下载 worker 的子进程一起结束。
        if token is not None:
            token.cancel()
        if done_event is not None:
            done_event.wait(timeout=INSTALL_CANCEL_SETTLE_TIMEOUT_SECONDS)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job["state"] not in {"succeeded", "failed", "cancelled"}:
                LOGGER.warning(
                    "取消任务 %s 后 %.1fs 内后台线程尚未收尾，强制标记为已取消",
                    job_id,
                    INSTALL_CANCEL_SETTLE_TIMEOUT_SECONDS,
                )
                self._mark_cancelled_locked(job)
            return self._snapshot(job)

    def shutdown(self) -> None:
        """网关关闭时清理仍在运行的下载/命令子进程树与排队任务。

        独立下载 worker 与 git/pip 命令都登记在取消令牌里；进程退出前遍历强杀
        可避免重启后残留孤儿进程占着模型缓存 .lock 文件。可重复调用。
        """

        token: _InstallCancellation | None = None
        done_event: threading.Event | None = None
        with self._condition:
            self._shutting_down = True
            self._queue.clear()
            for job in self._jobs.values():
                if job["state"] == "queued":
                    self._mark_cancelled_locked(job)
            token = self._active_cancel
            done_event = self._active_done
            self._condition.notify_all()
        if token is not None:
            token.cancel()
        if done_event is not None:
            done_event.wait(timeout=INSTALL_CANCEL_SETTLE_TIMEOUT_SECONDS)

    def _mark_cancelled_locked(self, job: dict) -> None:
        if job["state"] in {"succeeded", "failed", "cancelled"}:
            return
        job.update(
            state="cancelled",
            step="cancelled",
            message="已取消安装",
            error=None,
            progress=_progress_snapshot(None, "已取消安装"),
            finished_at=_utc_now(),
        )
        line = f"[{_utc_now()}] [{job['model_id']}] {job['message']}"
        job["logs"].append(line)
        self._append_log(line)

    def _run_job(
        self,
        job_id: str,
        hf_token: str | None = None,
        cancel_token: _InstallCancellation | None = None,
    ) -> None:
        token = cancel_token or _InstallCancellation()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job["state"] == "running":
                job.update(
                    state="running",
                    step="check",
                    started_at=_utc_now(),
                    message="开始处理模型资源",
                    progress=_progress_snapshot(None, "开始处理模型资源"),
                )

        def progress(event: InstallProgress) -> None:
            with self._lock:
                if token.is_set() or job_id in self._cancelled_jobs:
                    raise ModelInstallCancelledError("已取消安装")
                job = self._jobs.get(job_id)
                if job is not None and job["state"] in {"cancelled", "succeeded", "failed"}:
                    raise ModelInstallCancelledError("已取消安装")
            self._update(
                job_id,
                state="running",
                step=event.step,
                message=event.message,
                progress=_progress_snapshot(
                    event.fraction,
                    event.message,
                    transferred_bytes=event.transferred_bytes,
                    total_bytes=event.total_bytes,
                    bytes_per_second=event.bytes_per_second,
                    eta_seconds=event.eta_seconds,
                ),
                append_log=True,
            )

        try:
            with self._lock:
                model_id = self._jobs[job_id]["model_id"]
                operation = self._jobs[job_id]["operation"]
                mirror = self._jobs[job_id].get("mirror")
                source_config = self._jobs[job_id].get("source_config")
                model = self._catalog[model_id]
            self._installer.run(
                model,
                operation,
                progress,
                mirror=mirror,
                source_config=source_config,
                hf_token=hf_token,
                cancel_token=token,
            )
            if model.get("runtime_weight_policy") == "upstream_managed":
                self._prefetch_official_weights(job_id, model, token)
        except ModelInstallCancelledError:
            self._mark_cancelled(job_id)
        except Exception as exc:  # keep the concrete error visible to the UI
            if token.is_set() or job_id in self._cancelled_jobs:
                self._mark_cancelled(job_id)
            else:
                LOGGER.exception("模型资源任务失败: %s", job_id)
                # 有些异常（例如 httpx.ReadTimeout）的字符串表示是空串；直接透传会让
                # 任务消息和 error 都变成空，用户完全看不到失败原因，必须兜底成可读文案。
                failure_message = str(exc) or f"任务失败（{type(exc).__name__}）"
                self._update(
                    job_id,
                    state="failed",
                    step="failed",
                    message=failure_message,
                    error=failure_message,
                    progress=_progress_snapshot(None, failure_message),
                    finished_at=_utc_now(),
                    append_log=True,
                )
        else:
            if token.is_set() or job_id in self._cancelled_jobs:
                self._mark_cancelled(job_id)
            else:
                self._update(
                    job_id,
                    state="succeeded",
                    step="done",
                    message="模型资源已准备完成",
                    progress=_progress_snapshot(1.0, "模型资源已准备完成"),
                    finished_at=_utc_now(),
                    append_log=True,
                )
        finally:
            with self._lock:
                self._cancelled_jobs.discard(job_id)
                if self._active_job_id == job_id:
                    self._active_job_id = None
                if self._active_done is not None:
                    self._active_done.set()
                self._loop = None

    def _mark_cancelled(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                self._mark_cancelled_locked(job)

    def _prefetch_weight_usage(self, model: dict) -> tuple[Path, int]:
        """返回权重预取期间用于估算写入量的目录与基线字节数。

        upstream_managed 模型的权重由官方运行时下载到 provider 自己的缓存目录，
        安装器拿不到下载回调；这里按模型工作目录（runtime.cwd）的父目录估算写入量，
        例如 models/f5-tts/repo -> models/f5-tts、models/qwen3-asr/repo -> models/qwen3-asr。
        拿不到可写目录时退回 models/ 根目录，只用于展示“已写入多少”，不参与校验。
        """

        repo_root = self._installer.repo_root
        watch_dir = repo_root / "models"
        runtime = model.get("runtime") or {}
        cwd = runtime.get("cwd")
        if cwd:
            try:
                candidate = (repo_root / str(Path(cwd).parent)).resolve()
                candidate.relative_to(repo_root)
                watch_dir = candidate
            except (ValueError, OSError):
                pass
        baseline = ModelInstaller._directory_usage(watch_dir)[0] if watch_dir.exists() else 0
        return watch_dir, baseline

    def _prefetch_official_weights(
        self,
        job_id: str,
        model: dict,
        cancel_token: _InstallCancellation | None = None,
    ) -> None:
        """对 upstream_managed 模型，安装完成后立即预取官方权重。

        权重由官方运行时在首次加载时下载；这里在安装任务内主动触发一次
        warmup，让“下载”真的把权重拉下来，并让任务状态如实反映耗时。
        预取期间按模型缓存目录的写入量持续更新任务消息（官方运行时没有进度回调，
        但用户至少能看到“已写入多少”而不是一条固定文案）。
        只有 warmup 成功后才写入权重标记；失败则不写，状态回落为未安装。
        """
        token = cancel_token or _InstallCancellation()
        if token.is_set():
            raise ModelInstallCancelledError("已取消安装")
        if self._prefetch is None or self._loop is None:
            raise ModelInstallError("缺少权重预取环境，无法确认模型权重是否可用")
        initial_message = "正在预取官方权重，首次会下载并加载…"
        self._update(
            job_id,
            state="running",
            step="weights",
            message=initial_message,
            progress=_progress_snapshot(None, initial_message),
            append_log=True,
        )
        watch_dir, baseline = self._prefetch_weight_usage(model)
        future = asyncio.run_coroutine_threadsafe(self._prefetch(model["id"]), self._loop)
        last_message = initial_message
        meter = _TransferRateMeter()
        written = 0
        # 官方运行时下载权重期间没有进度回调，只能靠缓存目录体积判断是否还在推进。
        # 跨境链路常见“连接还在但体积完全不涨”，必须判失败；否则任务一直挂着，
        # 用户既看不到进度也等不到结果。
        last_growth_at = time.monotonic()
        while not future.done():
            if token.wait(2.0):
                future.cancel()
                raise ModelInstallCancelledError("已取消安装")
            previous = written
            if watch_dir.exists():
                written = max(0, ModelInstaller._directory_usage(watch_dir)[0] - baseline)
            if written > previous:
                last_growth_at = time.monotonic()
            elif time.monotonic() - last_growth_at >= PREFETCH_STALL_TIMEOUT_SECONDS:
                future.cancel()
                raise ModelInstallError(
                    "预取官方权重停滞超过 "
                    f"{int(PREFETCH_STALL_TIMEOUT_SECONDS // 60)} 分钟"
                    f"（已写入 {ModelInstaller._format_bytes(written)}）。"
                    "请检查网络后重试，已下载的部分会续传。"
                )
            if written <= 0:
                continue
            message = f"正在预取官方权重 已写入 {ModelInstaller._format_bytes(written)}（下载中）"
            if message == last_message:
                continue
            last_message = message
            speed, _ = meter.sample(written)
            self._update(
                job_id,
                message=message,
                progress=_progress_snapshot(
                    None, message, transferred_bytes=written, bytes_per_second=speed
                ),
            )
        if token.is_set():
            future.cancel()
            raise ModelInstallCancelledError("已取消安装")
        future.result()
        done_message = "官方权重预取完成"
        self._update(
            job_id,
            message=done_message,
            progress=_progress_snapshot(None, done_message, transferred_bytes=written),
            append_log=True,
        )
        self._installer.write_weights_marker(model["id"])

    def _update(self, job_id: str, append_log: bool = False, **values) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.update(values)
            if append_log:
                line = f"[{_utc_now()}] [{job['model_id']}] {job['message']}"
                job["logs"].append(line)
                self._append_log(line)

    def _append_log(self, line: str) -> None:
        if self._log_path is None:
            return
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def _trim_jobs(self) -> None:
        protected = {entry[0] for entry in self._queue}
        if self._active_job_id:
            protected.add(self._active_job_id)
        while len(self._order) > 20:
            for index, old_id in enumerate(self._order):
                if old_id not in protected:
                    self._order.pop(index)
                    self._jobs.pop(old_id, None)
                    break
            else:  # 超出上限的全是排队/执行中的作业，保留不裁
                break

    def _snapshot(self, job: dict) -> dict:
        snapshot = json.loads(json.dumps(job, ensure_ascii=False))
        # 排队中的作业给出 1-based 位次（1 = 下一个执行）；执行中/终态为 None（R-09）
        snapshot["queue_position"] = (
            self._queue_position(job["id"]) if job.get("state") == "queued" else None
        )
        return snapshot

    def _queue_position(self, job_id: str) -> int | None:
        for index, entry in enumerate(self._queue):
            if entry[0] == job_id:
                return index + 1
        return None
