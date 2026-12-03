"""IndexTTS2 运行时调优：按显存大小自动分档。

只用实例级 monkey-patch，不改官方仓库 models/index-tts/repo 的任何文件。

官方 IndexTTS2 有两块“本不必常驻”的模型会被无条件放进显存：

- Qwen 情感分类模型（约 1.1GB）：构造时 device_map="auto" 直接上卡，只在 use_emo_text（文本描述情感）时用。
- 语义编码器 semantic_model（w2v-BERT-2.0，fp32 约 1.15GB）：只在“换参考音频”时编码一次。

合计 5.15GB 常驻。6GB 显卡上这会越过边界，激活值退回 WDDM 共享内存，实测同一句 42s（RTF 7.6）；
把语义编码器搬到 CPU 后 13.1s（RTF 2.5）。但 8GB 及以上的显卡完全放得下，没必要牺牲。

因此按总显存分两档（INDEXTTS_VRAM_PROFILE 可强制覆盖为 full / low）：

    >= 8 GiB（full）：完全走官方路径，两块模型都留在显存，零改动、零音质风险。
    <  8 GiB（low） ：语义编码器与 Qwen 情感模型都搬 CPU，换取不溢出。

另有兜底：full 档若加载完剩余显存低于 MIN_FREE_AFTER_LOAD_MIB（被桌面/其他进程吃掉），
仍会自动把语义编码器搬走，避免“8GB 卡但只剩 300MB”的情况悄悄退化。

可选项：INDEXTTS_CFM_STEPS / INDEXTTS_CFM_CFG 覆盖官方写死的 25 步与 CFG 0.7
（infer_v2.py:637-638）。显存修好后降步数只剩约 12% 收益且损失音质，默认不启用。
"""
from __future__ import annotations

from collections import OrderedDict
import os
from typing import Optional

# 缓存分配器配置必须在首次 CUDA 分配前注入。start.ps1 / start.sh / provider YAML 也会设置，
# 这里再兜底一次，保证直接用 uvicorn 启动时同样生效——没有它，把模型搬回 CPU 后
# reserved 仍停在 5.3 GiB，6GB 卡上的溢出不会消失（实测 RTF 2.6 → 6.6）。
# Windows 不支持 expandable_segments（torch 会警告并静默回退），故不用该开关。
os.environ.setdefault(
    "PYTORCH_CUDA_ALLOC_CONF",
    "garbage_collection_threshold:0.85,max_split_size_mb:128",
)

SEMANTIC_DEVICES = ("auto", "cpu", "cuda")

# 总显存达到该值即走官方原始路径（GiB）
FULL_PROFILE_MIN_GIB = 8.0

# full 档的兜底阈值：加载完剩余显存低于此值就搬走语义编码器（MiB）
MIN_FREE_AFTER_LOAD_MIB = 900


def _env_int(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(float(raw))
    except ValueError:
        return None
    return value if value > 0 else None


def _env_float(name: str) -> Optional[float]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _total_vram_gib() -> float:
    try:
        import torch

        if torch.cuda.is_available():
            return torch.cuda.get_device_properties(0).total_memory / 2**30
    except Exception:
        pass
    return 0.0


def _free_vram_mib() -> float:
    try:
        import torch

        if torch.cuda.is_available():
            return torch.cuda.mem_get_info()[0] / 2**20
    except Exception:
        pass
    return float("inf")


def resolve_profile() -> dict:
    """按总显存决定档位；返回 profile / vram_gib / semantic_device / keep_emotion_on_gpu。"""
    raw = (os.environ.get("INDEXTTS_VRAM_PROFILE") or "auto").strip().lower()
    total = _total_vram_gib()
    if raw in ("full", "low"):
        name = raw
    elif not total:
        # 探测不到显存（纯 CPU 推理或无卡）：什么都不动
        name = "full"
    elif total >= FULL_PROFILE_MIN_GIB:
        name = "full"
    else:
        name = "low"
    full = name == "full"
    return {
        "profile": name,
        "vram_gib": round(total, 1),
        "semantic_device": None if full else "cpu",
        "keep_emotion_on_gpu": full,
    }


def resolve_semantic_device() -> Optional[str]:
    """语义编码器目标设备；None 表示保持官方默认（留在 GPU）。"""
    raw = (os.environ.get("INDEXTTS_SEMANTIC_DEVICE") or "auto").strip().lower()
    if raw == "cuda":
        return None
    if raw == "cpu":
        return "cpu"
    return resolve_profile()["semantic_device"]


def should_keep_emotion_model_on_gpu() -> bool:
    """Qwen 情感模型是否保留在显存。"""
    raw = (os.environ.get("INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return resolve_profile()["keep_emotion_on_gpu"]


def offload_semantic_model(tts, target: str = "cpu") -> bool:
    """把语义编码器移到 target 设备，并让 get_emb 仍在原设备上返回结果。"""
    model = getattr(tts, "semantic_model", None)
    if model is None or not hasattr(model, "to"):
        return False
    try:
        import torch
    except Exception:
        return False

    mean = getattr(tts, "semantic_mean", None)
    device = mean.device if mean is not None else torch.device("cuda")
    if device.type != "cuda":
        # 模型本来就整体跑在 CPU 上，无需处理
        return False

    try:
        model.to(target)
    except Exception:
        return False

    def get_emb(input_features, attention_mask):
        with torch.no_grad():
            vq_emb = model(
                input_features=input_features.to(target),
                attention_mask=attention_mask.to(target),
                output_hidden_states=True,
            )
            feat = vq_emb.hidden_states[17].to(device)
            return (feat - tts.semantic_mean) / tts.semantic_std

    tts.get_emb = get_emb
    try:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    return True


def offload_emotion_model(tts, target: str = "cpu") -> bool:
    """把 Qwen 情感分类模型搬到 target 设备，返回是否真的搬成功。

    该模型由官方用 ``device_map="auto"`` 加载（infer_v2.py:723-727），
    直接 ``model.to("cpu")`` 会抛 "You can't move a model that has some modules
    offloaded to cpu or disk"，异常一旦被吞掉，模型就继续躺在显存里——6GB 卡上
    这 1.1GB 正是溢出的临界点。所以先摘掉 accelerate 的 hook、清掉 hf_device_map，
    再执行搬运。
    """

    if should_keep_emotion_model_on_gpu():
        return False
    model = getattr(getattr(tts, "qwen_emo", None), "model", None)
    if model is None:
        return False
    before = _free_vram_mib()
    try:
        if getattr(model, "hf_device_map", None) is not None:
            from accelerate.hooks import remove_hook_from_module

            remove_hook_from_module(model, recurse=True)
            try:
                del model.hf_device_map
            except AttributeError:
                model.hf_device_map = None
        model.to(target)
    except Exception as exc:  # noqa: BLE001 - 搬不走只损失显存收益，不影响正确性
        print(f">> emotion model offload failed: {exc!r}", flush=True)
        return False
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    after = _free_vram_mib()
    if before != float("inf") and after != float("inf"):
        print(
            f">> emotion model moved to {target}, free VRAM {before:.0f} -> {after:.0f} MiB",
            flush=True,
        )
    return True


def apply_cfm_tuning(tts) -> Optional[dict]:
    """按环境变量覆盖 CFM 的采样步数 / CFG 强度；未配置时不做任何事。"""
    steps = _env_int("INDEXTTS_CFM_STEPS")
    cfg = _env_float("INDEXTTS_CFM_CFG")
    if steps is None and cfg is None:
        return None

    models = getattr(getattr(tts, "s2mel", None), "models", None)
    if not isinstance(models, dict) or "cfm" not in models:
        return None
    cfm = models["cfm"]
    original = cfm.inference

    def inference(mu, x_lens, prompt, style, f0, n_timesteps, temperature=1.0,
                  inference_cfg_rate=0.5):
        return original(
            mu, x_lens, prompt, style, f0,
            steps if steps is not None else n_timesteps,
            temperature=temperature,
            inference_cfg_rate=cfg if cfg is not None else inference_cfg_rate,
        )

    cfm.inference = inference
    return {"steps": steps, "cfg": cfg}


DEFAULT_PROMPT_CACHE_SIZE = 16


def _tensor_to_device(value, device):
    if value is not None and hasattr(value, "to"):
        return value.to(device)
    return value


def _tensor_to_cpu(value):
    if value is not None and hasattr(value, "detach"):
        return value.detach().cpu()
    return value


def install_prompt_lru_cache(tts, max_entries: Optional[int] = None) -> Optional[dict]:
    """为 IndexTTS2 实例加一层多角色参考音频特征 LRU 缓存（零显存增量，不改官方源码）。

    官方 infer_v2_5 仅保留 1 组 cache_spk_* / cache_emo_*，多角色交替对白会反复击穿缓存
    并在 6GB 卡的 CPU w2v-BERT 上重算；同时当 emo_audio_prompt == spk_audio_prompt 时，
    还会对同一份音频跑两遍 w2v-BERT。本包装器把已编码特征以 CPU Tensor 缓存（默认 16 角色），
    命中时 0.5ms 搬回目标设备并直接复用，彻底消灭重复编码。
    """
    if max_entries is None:
        raw = os.environ.get("INDEXTTS_PROMPT_CACHE_SIZE")
        if raw is None or not raw.strip():
            max_entries = DEFAULT_PROMPT_CACHE_SIZE
        else:
            try:
                max_entries = int(raw)
            except ValueError:
                max_entries = DEFAULT_PROMPT_CACHE_SIZE
    if max_entries <= 0 or not hasattr(tts, "infer"):
        return None
    if getattr(tts, "_bobogen_prompt_lru_installed", False):
        return {"max_entries": max_entries}

    spk_cache: OrderedDict[str, dict] = OrderedDict()
    emo_cache: OrderedDict[str, object] = OrderedDict()
    original_infer = tts.infer

    def _put_lru(cache: OrderedDict, key: str, value) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_entries:
            cache.popitem(last=False)

    def cached_infer(*args, **kwargs):
        spk_prompt = kwargs.get("spk_audio_prompt")
        if spk_prompt is None and len(args) >= 1:
            spk_prompt = args[0]
        emo_prompt = kwargs.get("emo_audio_prompt")
        effective_emo = emo_prompt or spk_prompt
        target_device = getattr(tts, "device", None)

        if spk_prompt and getattr(tts, "cache_spk_audio_prompt", None) != spk_prompt:
            entry = spk_cache.get(spk_prompt)
            if entry is not None:
                spk_cache.move_to_end(spk_prompt)
                tts.cache_spk_audio_prompt = spk_prompt
                tts.cache_spk_cond = _tensor_to_device(entry["spk_cond"], target_device)
                tts.cache_s2mel_style = _tensor_to_device(entry["s2mel_style"], target_device)
                tts.cache_s2mel_prompt = _tensor_to_device(entry["s2mel_prompt"], target_device)
                tts.cache_mel = _tensor_to_device(entry["mel"], target_device)

        if effective_emo and getattr(tts, "cache_emo_audio_prompt", None) != effective_emo:
            if (
                effective_emo == spk_prompt
                and getattr(tts, "cache_spk_audio_prompt", None) == spk_prompt
                and getattr(tts, "cache_spk_cond", None) is not None
            ):
                tts.cache_emo_audio_prompt = spk_prompt
                tts.cache_emo_cond = tts.cache_spk_cond
            else:
                cached_emo = emo_cache.get(effective_emo)
                if cached_emo is not None:
                    emo_cache.move_to_end(effective_emo)
                    tts.cache_emo_audio_prompt = effective_emo
                    tts.cache_emo_cond = _tensor_to_device(cached_emo, target_device)

        result = original_infer(*args, **kwargs)

        cur_spk = getattr(tts, "cache_spk_audio_prompt", None)
        if cur_spk and getattr(tts, "cache_spk_cond", None) is not None:
            _put_lru(
                spk_cache,
                cur_spk,
                {
                    "spk_cond": _tensor_to_cpu(getattr(tts, "cache_spk_cond", None)),
                    "s2mel_style": _tensor_to_cpu(getattr(tts, "cache_s2mel_style", None)),
                    "s2mel_prompt": _tensor_to_cpu(getattr(tts, "cache_s2mel_prompt", None)),
                    "mel": _tensor_to_cpu(getattr(tts, "cache_mel", None)),
                },
            )
            # 同一份音频作为默认情感参考时，直接同步复用 spk_cond，避免下次再跑第二遍 w2v-BERT
            if (
                effective_emo == cur_spk
                and getattr(tts, "cache_emo_audio_prompt", None) != cur_spk
            ):
                tts.cache_emo_audio_prompt = cur_spk
                tts.cache_emo_cond = tts.cache_spk_cond

        cur_emo = getattr(tts, "cache_emo_audio_prompt", None)
        if cur_emo and cur_emo != cur_spk and getattr(tts, "cache_emo_cond", None) is not None:
            _put_lru(emo_cache, cur_emo, _tensor_to_cpu(getattr(tts, "cache_emo_cond", None)))

        return result

    tts.infer = cached_infer
    tts._bobogen_prompt_lru_installed = True
    tts._bobogen_prompt_lru_caches = (spk_cache, emo_cache)
    return {"max_entries": max_entries}


def apply(tts) -> dict:
    """在模型（含 Qwen 释放）处理完后调用一次，返回实际生效的配置。"""
    profile = resolve_profile()
    applied: dict = {"profile": profile["profile"], "vram_gib": profile["vram_gib"]}

    target = resolve_semantic_device()
    if target and offload_semantic_model(tts, target):
        applied["semantic_device"] = target
    elif target is None and _free_vram_mib() < MIN_FREE_AFTER_LOAD_MIB:
        # 大显存也可能被其他进程吃掉，剩余不足时自动降级
        if offload_semantic_model(tts, "cpu"):
            applied["semantic_device"] = "cpu"
            applied["fallback"] = "low_free_vram"

    cfm = apply_cfm_tuning(tts)
    if cfm:
        applied["cfm"] = cfm

    lru = install_prompt_lru_cache(tts)
    if lru:
        applied["prompt_cache"] = lru
    return applied
