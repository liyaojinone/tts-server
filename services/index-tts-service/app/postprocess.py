"""语速 / 音高 / 音量后处理。

背景：IndexTTS 2 官方 2.0 的 `infer()` 只接受参考音频、八维情绪向量、文本情绪描述，
不接收 `speed` / `pitch` / `volume`。客户端调试台的下发链路是通的，但模型侧没有消费者，
所以默认参数下如果直接忽略，页面上三个滑杆就是无效控件。

这里的做法是显式后处理，而不是冒充模型原生能力：
- 变速：librosa 相位声码器 time_stretch，只改时长不改音高；
- 变调：pitch_shift，只改音高不改时长（半音）；
- 音量：线性增益。

三项都是默认值（1.0 / 0.0 / 1.0）时完全跳过，不读文件、不加载 librosa，
因此常规合成的耗时与音质不受影响。设置 `INDEXTTS_DISABLE_POSTPROCESS=1` 可整体关闭。
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any, Optional

SPEED_RANGE = (0.5, 2.0)
PITCH_RANGE = (-12.0, 12.0)
VOLUME_RANGE = (0.0, 2.0)

_EPSILON = 1e-3


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class PostProcessSettings:
    """生效中的后处理参数（已完成范围钳制）。"""

    speed: float
    pitch: float
    volume: float

    @property
    def is_noop(self) -> bool:
        return (
            abs(self.speed - 1.0) < _EPSILON
            and abs(self.pitch) < _EPSILON
            and abs(self.volume - 1.0) < _EPSILON
        )

    def as_dict(self) -> dict[str, float]:
        return {"speed": self.speed, "pitch": self.pitch, "volume": self.volume}


def _coerce_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return parsed


def postprocess_disabled() -> bool:
    raw = os.environ.get("INDEXTTS_DISABLE_POSTPROCESS")
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def resolve_postprocess(parameters: Any) -> Optional[PostProcessSettings]:
    """从请求参数解析后处理设置；全默认或已关闭时返回 None。"""

    if postprocess_disabled():
        return None
    if parameters is None:
        return None

    speed = _clamp(_coerce_float(getattr(parameters, "speed", 1.0), 1.0), *SPEED_RANGE)
    pitch = _clamp(_coerce_float(getattr(parameters, "pitch", 0.0), 0.0), *PITCH_RANGE)
    volume = _clamp(_coerce_float(getattr(parameters, "volume", 1.0), 1.0), *VOLUME_RANGE)

    settings = PostProcessSettings(speed=speed, pitch=pitch, volume=volume)
    return None if settings.is_noop else settings


def apply_to_file(path: str | Path, settings: PostProcessSettings) -> dict[str, float]:
    """就地处理 wav 文件，返回实际生效的参数。"""

    if settings.is_noop:
        return settings.as_dict()

    try:
        import librosa
        import numpy as np
        import soundfile as sf
    except ImportError as error:  # pragma: no cover - 部署环境自带
        raise ValueError(
            "speed/pitch/volume 需要 librosa 与 soundfile，当前环境缺失；"
            "请安装依赖或用 INDEXTTS_DISABLE_POSTPROCESS=1 关闭后处理"
        ) from error

    samples, sample_rate = sf.read(str(path), dtype="float32", always_2d=False)
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    if samples.size == 0:
        return settings.as_dict()

    audio = np.asarray(samples, dtype="float32")
    # 变速：rate > 1 更快（时长变短），不改音高
    if abs(settings.speed - 1.0) >= _EPSILON:
        audio = librosa.effects.time_stretch(audio, rate=settings.speed)
    # 变调：半音，保持时长
    if abs(settings.pitch) >= _EPSILON:
        audio = librosa.effects.pitch_shift(y=audio, sr=sample_rate, n_steps=settings.pitch)
    # 音量：线性增益
    if abs(settings.volume - 1.0) >= _EPSILON:
        audio = audio * settings.volume

    audio = np.clip(audio, -1.0, 1.0)
    sf.write(str(path), audio, sample_rate, subtype="PCM_16")
    return settings.as_dict()
