"""IndexTTS2 情感参数翻译层。

客户端上层用的是语义化参数（`parameters.emotion` 预设标签、`parameters.instruction`
文本描述、`parameters.emotion_intensity` 强度），而引擎 `IndexTTS2.infer()` 只认三样：
`emo_vector`（8 维数值）、`use_emo_text` + `emo_text`（走 Qwen 情感分类）、`emo_alpha`（强度）。
本模块把前者翻译成后者，服务层之外（客户端、网关、官方仓库）都不需要改动。

8 维顺序由官方 `QwenEmotion.desired_vector_order` 固定（indextts/infer_v2.py:743）：

    [高兴 happy, 愤怒 angry, 悲伤 sad, 恐惧 afraid, 反感 disgusted,
     低落 melancholic, 惊讶 surprised, 自然 calm]

顺序错一位情绪就会串味，改动前务必对照官方代码。
"""
from __future__ import annotations

from typing import Any, Optional

VECTOR_DIM = 8

EMOTION_LABELS = (
    "happy",
    "angry",
    "sad",
    "afraid",
    "disgusted",
    "melancholic",
    "surprised",
    "calm",
)

# 与 indextts/infer_v2.py:345 的 emo_bias 保持一致
EMO_BIAS = (0.9375, 0.875, 1.0, 1.0, 0.9375, 0.9375, 0.6875, 0.5625)

# 与 indextts/infer_v2.py:348-352 一致：情感总和不得超过 0.8，否则整体等比缩放
MAX_EMOTION_SUM = 0.8

# 客户端传入的情感标签（含中文与历史别名）→ 8 维下标
_LABEL_INDEX = {
    # happy
    "happy": 0, "高兴": 0, "开心": 0, "快乐": 0, "喜悦": 0,
    # angry
    "angry": 1, "愤怒": 1, "生气": 1, "恼怒": 1,
    # sad
    "sad": 2, "悲伤": 2, "难过": 2, "伤心": 2,
    # afraid
    "afraid": 3, "fearful": 3, "fear": 3, "恐惧": 3, "害怕": 3, "惊恐": 3,
    # disgusted
    "disgusted": 4, "disgust": 4, "反感": 4, "厌恶": 4, "恶心": 4,
    # melancholic
    "melancholic": 5, "melancholy": 5, "低落": 5, "沮丧": 5, "忧郁": 5,
    # surprised
    "surprised": 6, "surprise": 6, "惊讶": 6, "吃惊": 6, "惊喜": 6,
    # calm / neutral
    "calm": 7, "自然": 7, "平静": 7, "冷静": 7, "neutral": 7, "中性": 7,
}


def _field(parameters: Any, name: str) -> Any:
    if parameters is None:
        return None
    if isinstance(parameters, dict):
        return parameters.get(name)
    return getattr(parameters, name, None)


def _as_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _coerce_alpha(value: Any, default: float = 1.0) -> float:
    """强度统一收敛到 [0, 1]。引擎内部还会再 clamp 一次，这里先挡住异常值。"""
    number = _as_number(value)
    if number is None:
        return default
    return max(0.0, min(1.0, number))


def emotion_index(label: Any) -> Optional[int]:
    """把情感标签映射成 8 维下标，未知标签返回 None。"""
    text = _as_text(label)
    if text is None:
        return None
    index = _LABEL_INDEX.get(text.lower())
    if index is None:
        index = _LABEL_INDEX.get(text)
    return index


def emotion_to_vector(label: Any) -> Optional[list[float]]:
    """情感标签 → 未加权的 one-hot 向量（长度为 8）。"""
    index = emotion_index(label)
    if index is None:
        return None
    vector = [0.0] * VECTOR_DIM
    vector[index] = 1.0
    return vector


def normalize_vector(vector: list[float], apply_bias: bool = True) -> list[float]:
    """复刻官方 webui 的归一化：先乘情感偏置，再做 0.8 总和封顶。

    对应 indextts/infer_v2.py:340-354。API 路径的 infer() 不做这一步，
    所以服务层必须自己算，否则情感强度会明显强于官方 WebUI。
    """
    values = [float(x) for x in vector]
    if apply_bias:
        values = [value * bias for value, bias in zip(values, EMO_BIAS)]
    total = sum(values)
    if total > MAX_EMOTION_SUM:
        scale = MAX_EMOTION_SUM / total
        values = [value * scale for value in values]
    return values


def coerce_vector(value: Any) -> Optional[list[float]]:
    """校验调用方直接传入的 emo_vector（必须是 8 个数字）。"""
    if not isinstance(value, (list, tuple)) or len(value) != VECTOR_DIM:
        return None
    numbers = []
    for item in value:
        number = _as_number(item)
        if number is None:
            return None
        numbers.append(max(0.0, number))
    return numbers


def resolve_emotion_controls(
    parameters: Any,
    extra: Optional[dict] = None,
    has_emotion_reference: bool = False,
) -> dict:
    """把上行参数翻译成引擎情感入参。

    优先级（高 → 低）：
      1. extra.emo_vector            调用方直接给数值，原样使用
      2. extra.use_emo_text/emo_text 调用方显式要求走文本情感
      3. parameters.instruction      文本描述情感（Qwen 分类，CPU 上约 10 秒）
      4. parameters.emotion          预设标签 → 8 维向量

    当请求带了情感参考音频（emo_audio_prompt）时，3 和 4 一律让位：
    引擎在 emo_vector/use_emo_text 存在时会丢弃情感参考音频
    （indextts/infer_v2.py:396-399），而客户端在参考音频模式下同时会带上
    parameters.emotion 和一句模板化的 instruction，照搬会把这个本来可用的
    链路打坏。
    """
    extra = dict(extra or {})
    raw_alpha = extra.get("emo_alpha")
    if raw_alpha is None:
        raw_alpha = _field(parameters, "emotion_intensity")
    # 缺省强度按实现方式区分：带情感参考音频时对齐官方 WebUI 的 0.65
    # （官方认为 1.0 偏满，会把参考音频的情绪整个压在原音色上）；标签、向量、
    # 文本三档没有参考音频参与混合，维持 1.0 才与既有成品一致。
    alpha = _coerce_alpha(raw_alpha, default=0.65 if has_emotion_reference else 1.0)

    explicit_vector = coerce_vector(extra.get("emo_vector"))
    if explicit_vector is not None:
        return _plan(explicit_vector, alpha, False, None, "extra.emo_vector")

    extra_text = _as_text(extra.get("emo_text"))
    wants_text = _as_bool(extra.get("use_emo_text")) or extra_text is not None
    if wants_text:
        return _plan(None, alpha, True, extra_text, "extra.emo_text")

    if has_emotion_reference:
        return _plan(None, alpha, False, None, "none")

    instruction = _as_text(_field(parameters, "instruction"))
    if instruction:
        return _plan(None, alpha, True, instruction, "instruction")

    vector = emotion_to_vector(_field(parameters, "emotion"))
    if vector is not None:
        return _plan(normalize_vector(vector), alpha, False, None, "emotion")

    return _plan(None, alpha, False, None, "none")


def _plan(
    vector: Optional[list[float]],
    alpha: float,
    use_emo_text: bool,
    emo_text: Optional[str],
    source: str,
) -> dict:
    return {
        "emo_vector": vector,
        "emo_alpha": alpha,
        "use_emo_text": use_emo_text,
        "emo_text": emo_text,
        "source": source,
    }
