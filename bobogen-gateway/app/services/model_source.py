"""Project-local model download source configuration.

The configuration in this module is deliberately process-scoped.  The gateway
never writes source variables to the user's machine-wide environment and never
changes model IDs, cache locations, or upstream repositories.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from threading import RLock
from typing import Mapping
from urllib.parse import urlsplit


DEFAULT_HF_ENDPOINT = "https://huggingface.co"
# 产品只暴露一个“镜像加速”开关：打开后 HF 权重与 pip 依赖都走国内镜像。
DEFAULT_MIRROR_HF_ENDPOINT = "https://hf-mirror.com"
DEFAULT_MIRROR_PIP_INDEX_URL = "https://mirrors.aliyun.com/pypi/simple/"
DEFAULT_MODELSCOPE_DOMAIN = "www.modelscope.cn"

# pip 索引预设：客户端下拉、服务端选源与失败换源共用同一份清单。
# 顺序即「测速不可用时的回退顺序」。实测各镜像差异极大（同一制品可能相差
# 上百倍），所以这里只提供候选，实际使用哪个由测速结果决定。
PIP_INDEX_PRESETS: tuple[dict[str, str], ...] = (
    {
        "id": "tencent",
        "label": "腾讯云",
        "url": "https://mirrors.cloud.tencent.com/pypi/simple/",
    },
    {
        "id": "ustc",
        "label": "中科大",
        "url": "https://mirrors.ustc.edu.cn/pypi/simple/",
    },
    {
        "id": "tuna",
        "label": "清华 TUNA",
        "url": "https://pypi.tuna.tsinghua.edu.cn/simple/",
    },
    {
        "id": "aliyun",
        "label": "阿里云",
        "url": "https://mirrors.aliyun.com/pypi/simple/",
    },
    {
        "id": "huawei",
        "label": "华为云",
        "url": "https://repo.huaweicloud.com/repository/pypi/simple/",
    },
    {
        "id": "pypi",
        "label": "PyPI 官方",
        "url": "https://pypi.org/simple/",
    },
)


def pip_index_presets() -> list[dict[str, str]]:
    """返回预设清单副本，避免调用方改到模块常量。"""

    return [dict(item) for item in PIP_INDEX_PRESETS]


def pip_index_label(index_url: str | None) -> str:
    """把索引地址映射回可读名称；未知地址原样返回。"""

    if not index_url:
        return "未配置"
    for preset in PIP_INDEX_PRESETS:
        if preset["url"] == index_url:
            return preset["label"]
    return index_url


def pip_index_candidates(primary: str | None) -> list[str]:
    """候选顺序：显式配置的源优先，其后补上不重复的预设。"""

    ordered: list[str] = []
    if primary:
        ordered.append(primary)
    for preset in PIP_INDEX_PRESETS:
        url = preset["url"]
        if url not in ordered:
            ordered.append(url)
    return ordered


# This is a source-capability manifest, not a second model download manifest.
# It records which client families are used by the currently supported model
# services so that one UI switch can produce the right child-process env.
# 每条 profile 的 mirror 描述该模型能用上哪些加速通道，供客户端直接展示，
# 客户端不写死任何模型 id。
MODEL_SOURCE_PROFILES: dict[str, dict] = {
    "cosyvoice2": {
        "platforms": ["modelscope", "huggingface"],
        "support": "mixed",
        "note": "运行时主要使用 ModelScope；当前安装清单还包含 Hugging Face 资源。",
        "mirror": {
            "level": "full",
            "channels": ["huggingface", "pip"],
            "limitations": [],
        },
    },
    "gpt_sovits_v2pro": {
        "platforms": ["huggingface", "modelscope", "raw_url"],
        "support": "partial",
        "note": "同时存在 HF、ModelScope、固定 raw URL，且上游有硬编码 endpoint。",
        "mirror": {
            "level": "full",
            "channels": ["huggingface", "pip"],
            "limitations": [
                "上游运行时会把 HF_ENDPOINT 强制固定为 hf-mirror.com，镜像开关无法控制这一部分"
            ],
        },
    },
    "index_tts_2": {
        "platforms": ["huggingface", "modelscope"],
        "support": "mixed",
        "note": "主模型及多个运行时依赖分布在 Hugging Face 和 ModelScope。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": [],
        },
    },
    "index_tts_2_5": {
        "platforms": ["huggingface", "modelscope"],
        "support": "mixed",
        "note": "主模型及多个运行时依赖分布在 Hugging Face 和 ModelScope。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": [],
        },
    },
    "qwen3_tts": {
        "platforms": ["huggingface", "modelscope"],
        "support": "full",
        "note": "Qwen3-TTS 0.6B-Base 权重在 Hugging Face 与 ModelScope 均有官方发布（Apache 2.0）。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": [],
        },
    },
    "zipvoice_distill": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "ZipVoice Distill 与 Vocos 声码器通过 Hugging Face Hub（支持镜像加速）下载（Apache 2.0）。",
        "mirror": {
            "level": "full",
            "channels": ["huggingface", "pip"],
            "limitations": [],
        },
    },
    "voxcpm2": {
        "platforms": ["huggingface", "modelscope"],
        "support": "conditional",
        "note": "主模型使用 HF，可选降噪器使用 ModelScope；当前适配器优先只读本地文件。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": ["服务运行时强制只读本地文件，镜像只在安装阶段生效"],
        },
    },
    "stable_audio_3_small_sfx": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "Stable Audio 3 Small-SFX 通过 Hugging Face Hub 获取模型文件。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": ["Hugging Face 路径需要 Token 并接受使用条款；ModelScope 路径不需要"],
        },
    },
    "stable_audio_3_small_music": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "Stable Audio 3 Small-Music 通过 Hugging Face Hub 获取模型文件。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": ["Hugging Face 路径需要 Token 并接受使用条款；ModelScope 路径不需要"],
        },
    },
    "stable_audio_3_medium": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "Stable Audio 3 Medium 通过 Hugging Face Hub 获取模型文件。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": ["Hugging Face 路径需要 Token 并接受使用条款；ModelScope 路径不需要"],
        },
    },
    "qwen3_asr_0_6b": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "Qwen3-ASR 0.6B 使用 Transformers/Hugging Face Hub。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": [],
        },
    },
    "qwen3_asr_1_7b": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "Qwen3-ASR 1.7B 使用 Transformers/Hugging Face Hub。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": [],
        },
    },
    "qwen3_forced_aligner_0_6b": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "ForcedAligner 使用 Transformers/Hugging Face Hub。",
        "mirror": {
            "level": "full",
            "channels": ["modelscope", "huggingface", "pip"],
            "limitations": [],
        },
    },
    "campplus_speaker_diarization": {
        "platforms": ["modelscope"],
        "support": "full",
        "note": "CAM++ 通过 ModelScope pipeline 获取模型。",
        "mirror": {
            "level": "partial",
            "channels": ["modelscope", "pip"],
            "limitations": [
                "权重来自 ModelScope 国内源，本身无需镜像加速",
                "torch 等部分依赖固定从 PyTorch 官方源下载，pip 镜像不生效",
            ],
        },
    },
    "tiger-dnr": {
        "platforms": ["huggingface"],
        "support": "full",
        "note": "TIGER-DnR 基于 Hugging Face Hub mixin 获取权重。",
        "mirror": {
            "level": "full",
            "channels": ["huggingface", "pip"],
            "limitations": [],
        },
    },
}

# 未登记模型：不承诺任何加速通道。
DEFAULT_MIRROR_CAPABILITY: dict[str, object] = {
    "level": "none",
    "channels": [],
    "limitations": [],
}


class ModelSourceConfigError(ValueError):
    """Raised when the project-local source configuration is invalid."""


def _optional_text(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ModelSourceConfigError(f"{field} 必须是字符串或 null")
    value = value.strip()
    return value or None


def normalize_hf_endpoint(value: object) -> str | None:
    endpoint = _optional_text(value, "hf_endpoint")
    if endpoint is None:
        return None
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ModelSourceConfigError("hf_endpoint 必须是带 http:// 或 https:// 的完整地址")
    if parsed.query or parsed.fragment:
        raise ModelSourceConfigError("hf_endpoint 不应包含 query 或 fragment")
    return endpoint.rstrip("/")


def normalize_modelscope_domain(value: object) -> str | None:
    domain = _optional_text(value, "modelscope_domain")
    if domain is None:
        return None

    # ModelScope's environment variable is a host/domain value in the
    # installed SDK.  Accept a pasted https:// URL for usability, then store
    # the host only so the child process receives the expected form.
    if "://" in domain:
        parsed = urlsplit(domain)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ModelSourceConfigError("modelscope_domain 必须是域名或 http(s) 地址")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ModelSourceConfigError("modelscope_domain 不应包含路径、query 或 fragment")
        domain = parsed.netloc

    if any(char.isspace() for char in domain) or "/" in domain or "?" in domain or "#" in domain:
        raise ModelSourceConfigError("modelscope_domain 只能填写域名（例如 www.modelscope.cn）")
    if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", domain):
        raise ModelSourceConfigError("modelscope_domain 不是有效的域名")
    return domain.rstrip(".")


def normalize_pip_index_url(value: object) -> str | None:
    """校验 pip 镜像地址；pip 需要 /simple/ 之类的路径，因此保留调用方写法。"""

    index_url = _optional_text(value, "pip_index_url")
    if index_url is None:
        return None
    parsed = urlsplit(index_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ModelSourceConfigError("pip_index_url 必须是带 http:// 或 https:// 的完整地址")
    if parsed.query or parsed.fragment:
        raise ModelSourceConfigError("pip_index_url 不应包含 query 或 fragment")
    return index_url


_UNSET: object = object()


def _config_switch(payload: Mapping[str, object], field: str, legacy: object) -> bool:
    """读取开关；显式新字段优先，其次兼容旧版单开关 enabled。"""

    if field in payload:
        value = payload[field]
        if not isinstance(value, bool):
            raise ModelSourceConfigError(f"{field} 必须是布尔值")
        return value
    if legacy is not _UNSET:
        # 旧配置/旧客户端只有一个总开关：缺少的新开关沿用它的值。
        return bool(legacy)
    return False


@dataclass(frozen=True)
class ModelSourceConfig:
    """两个互相独立的下载加速开关及其端点。

    - modelscope_enabled：模型权重通道（HF 镜像 + ModelScope）。
    - pip_mirror_enabled：pip 依赖安装镜像。

    端点字段只在对应开关打开时才有值；关闭时统一为 None，因此调用方
    可以直接用「端点是否存在」判断是否还需要处理镜像域名（NO_PROXY 等）。
    """

    modelscope_enabled: bool = False
    pip_mirror_enabled: bool = False
    hf_endpoint: str | None = None
    modelscope_domain: str | None = None
    pip_index_url: str | None = None

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "ModelSourceConfig":
        legacy = payload.get("enabled", _UNSET)
        if legacy is not _UNSET and not isinstance(legacy, bool):
            raise ModelSourceConfigError("enabled 必须是布尔值")

        modelscope_enabled = _config_switch(payload, "modelscope_enabled", legacy)
        pip_mirror_enabled = _config_switch(payload, "pip_mirror_enabled", legacy)

        # 先统一校验（非法地址即使开关关闭也报 400），再按开关补默认值/清空。
        hf_endpoint = normalize_hf_endpoint(payload.get("hf_endpoint"))
        modelscope_domain = normalize_modelscope_domain(payload.get("modelscope_domain"))
        pip_index_url = normalize_pip_index_url(payload.get("pip_index_url"))

        if modelscope_enabled:
            # 开关打开时调用方无需填写地址，缺省即走内置国内镜像；
            # 显式传入的自定义地址仍然保留（API 兼容）。
            hf_endpoint = hf_endpoint or DEFAULT_MIRROR_HF_ENDPOINT
            modelscope_domain = modelscope_domain or DEFAULT_MODELSCOPE_DOMAIN
        else:
            # 关闭镜像时清空端点：权重回到官方 Hugging Face，也不应残留
            # 需要直连代理的镜像域名。
            hf_endpoint = None
            modelscope_domain = None

        if pip_mirror_enabled:
            pip_index_url = pip_index_url or DEFAULT_MIRROR_PIP_INDEX_URL
        else:
            pip_index_url = None

        return cls(
            modelscope_enabled=modelscope_enabled,
            pip_mirror_enabled=pip_mirror_enabled,
            hf_endpoint=hf_endpoint,
            modelscope_domain=modelscope_domain,
            pip_index_url=pip_index_url,
        )

    @property
    def has_mirror_endpoints(self) -> bool:
        """是否需要处理镜像域名的直连代理（NO_PROXY）逻辑。"""

        return bool(self.hf_endpoint or self.modelscope_domain)

    def to_dict(self) -> dict[str, object]:
        return {
            "modelscope_enabled": self.modelscope_enabled,
            "pip_mirror_enabled": self.pip_mirror_enabled,
            "hf_endpoint": self.hf_endpoint,
            "modelscope_domain": self.modelscope_domain,
            "pip_index_url": self.pip_index_url,
        }

    def env_for(self, model_id: str) -> dict[str, str]:
        """Return only source variables applicable to one model process."""

        profile = MODEL_SOURCE_PROFILES.get(model_id, {})
        platforms = set(profile.get("platforms", []))
        env: dict[str, str] = {}
        if self.modelscope_enabled:
            if "huggingface" in platforms and self.hf_endpoint:
                env["HF_ENDPOINT"] = self.hf_endpoint
                # The Qwen launcher already understands this compatibility name;
                # setting both avoids an inherited stale value taking precedence.
                if model_id.startswith("qwen3_"):
                    env["QWEN3_ASR_HF_ENDPOINT"] = self.hf_endpoint
            if "modelscope" in platforms and self.modelscope_domain:
                env["MODELSCOPE_DOMAIN"] = self.modelscope_domain
        # pip 镜像与模型平台无关：所有模型安装依赖时都走国内 PyPI 镜像。
        if self.pip_mirror_enabled and self.pip_index_url:
            env["PIP_INDEX_URL"] = self.pip_index_url
        return env


class ModelSourceConfigStore:
    """Load and atomically persist the source config under the project root."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = RLock()
        self._config = self._load()

    def _load(self) -> ModelSourceConfig:
        if not self.path.exists():
            return ModelSourceConfig()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ModelSourceConfigError(f"无法读取模型源配置: {self.path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ModelSourceConfigError("模型源配置必须是 JSON 对象")
        return ModelSourceConfig.from_mapping(payload)

    def get(self) -> ModelSourceConfig:
        with self._lock:
            return self._config

    def update(self, payload: Mapping[str, object]) -> ModelSourceConfig:
        with self._lock:
            merged = self._config.to_dict()
            merged.update(payload)
            if "enabled" in payload:
                # 兼容旧客户端/旧页面：仍只提交总开关时按「两个开关同值」处理，
                # 显式提交的新开关优先。
                legacy = payload["enabled"]
                if "modelscope_enabled" not in payload:
                    merged["modelscope_enabled"] = legacy
                if "pip_mirror_enabled" not in payload:
                    merged["pip_mirror_enabled"] = legacy
            config = ModelSourceConfig.from_mapping(merged)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(f".{self.path.name}.tmp")
            temporary.write_text(
                json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.path)
            self._config = config
            return config


def source_profile(model_id: str) -> dict[str, object]:
    """Return a JSON-safe copy for catalog/status responses."""

    profile = MODEL_SOURCE_PROFILES.get(
        model_id,
        {
            "platforms": [],
            "support": "unknown",
            "note": "尚未登记下载客户端。",
            "mirror": DEFAULT_MIRROR_CAPABILITY,
        },
    )
    mirror = profile.get("mirror") or DEFAULT_MIRROR_CAPABILITY
    return {
        "platforms": list(profile["platforms"]),
        "support": profile["support"],
        "note": profile["note"],
        "mirror": {
            "level": mirror["level"],
            "channels": list(mirror["channels"]),
            "limitations": list(mirror["limitations"]),
        },
    }
