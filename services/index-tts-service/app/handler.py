from contextlib import contextmanager
from pathlib import Path
import json
import os
import sys
import tempfile
import threading

from bobogen_protocol.models import CloneResponse, CloneStatusResponse, HealthResponse, Voice, VoicesResponse
from bobogen_service_kit.profiles import ProfileStore

from app import postprocess
from app.emotion import resolve_emotion_controls
from app.runtime_tuning import apply as apply_runtime_tuning
from app.runtime_tuning import offload_emotion_model


ROOT_DIR = Path(__file__).resolve().parents[3]
INDEXTTS_REPO_DIR = Path(os.environ.get("INDEXTTS_REPO_DIR", ROOT_DIR / "models" / "index-tts" / "repo"))
INDEXTTS_MODEL_DIR = Path(os.environ.get("INDEXTTS_MODEL_DIR", ROOT_DIR / "models" / "index-tts" / "checkpoints"))

if str(INDEXTTS_REPO_DIR) not in sys.path:
    sys.path.insert(0, str(INDEXTTS_REPO_DIR))

# indextts 包的 infer_v2.py/infer.py 在 import 时把 HF_HUB_CACHE 硬编码为相对路径
# ./checkpoints/hf_cache，会覆盖 start.ps1 设置的 HUGGINGFACE_HUB_CACHE，导致运行期
# 找不到安装器写入 models/index-tts/hf-home/hub 的权重（w2v-bert 等）。
# 模块导入时先固定一次，_ensure_tts 在 import 上游模块后再固定一次。
INDEXTTS_HF_HOME = ROOT_DIR / "models" / "index-tts" / "hf-home"
INDEXTTS_HF_HUB_CACHE = INDEXTTS_HF_HOME / "hub"

os.environ["HF_HOME"] = str(INDEXTTS_HF_HOME)
os.environ["HF_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
os.environ["HUGGINGFACE_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import huggingface_hub.constants as _HF_CONSTANTS  # noqa: E402


def pin_huggingface_cache() -> None:
    """把 Hugging Face 缓存固定到项目内 hf-home。

    indextts 的 infer_v2.py/infer.py 在 import 时把 HF_HUB_CACHE 写成相对路径，
    运行期再加载权重会找不到安装器下载的文件；huggingface_hub 通过
    constants.HF_HUB_CACHE 取缓存目录，因此每次 import 上游模块后都要重新固定。
    """

    os.environ["HF_HOME"] = str(INDEXTTS_HF_HOME)
    os.environ["HF_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
    os.environ["HUGGINGFACE_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
    _HF_CONSTANTS.HF_HOME = str(INDEXTTS_HF_HOME)
    _HF_CONSTANTS.HF_HUB_CACHE = str(INDEXTTS_HF_HUB_CACHE)


pin_huggingface_cache()


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DEFAULT_MAX_REFERENCE_SECONDS = 8.0


def resolve_max_reference_seconds() -> float:
    """参考音频裁剪上限（秒）。设为 0 或负数表示关闭裁剪。"""
    raw = os.environ.get("INDEXTTS_MAX_REFERENCE_SECONDS")
    if raw is None:
        return DEFAULT_MAX_REFERENCE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MAX_REFERENCE_SECONDS
    return value if value > 0 else 0.0


def _soundfile_duration(path):
    try:
        import soundfile as sf

        info = sf.info(str(path))
        if info.samplerate <= 0:
            return None
        return info.frames / float(info.samplerate)
    except Exception:
        return None


def limit_reference_audio(path, max_seconds):
    """把参考音频裁剪到 max_seconds 以内，返回 (使用的路径, 待清理的临时路径)。

    引擎自身在 indextts/infer_v2.py:435 已把参考音频截到 15 秒，但实测 15 秒的参考
    会把峰值显存顶到 6.17GiB（6GB 显卡溢出到共享内存，RTF 由约 3 退化到 5 以上），
    8 秒以内稳定在 5.7GiB。官方仓库保持与上游一致，因此在服务层做裁剪。
    无法解码的文件按原样放行，不阻断合成。
    """
    if not path or max_seconds <= 0:
        return path, None

    duration = _soundfile_duration(path)
    if duration is not None and duration <= max_seconds:
        return path, None

    try:
        import librosa
        import soundfile as sf

        samples, sample_rate = librosa.load(str(path), sr=None, mono=True)
    except Exception:
        return path, None

    if sample_rate <= 0 or getattr(samples, "size", 0) == 0:
        return path, None
    limit = int(max_seconds * sample_rate)
    if samples.size <= limit:
        return path, None

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
        trimmed_path = handle.name
    try:
        sf.write(trimmed_path, samples[:limit], sample_rate, subtype="PCM_16")
    except Exception:
        if Path(trimmed_path).exists():
            os.unlink(trimmed_path)
        return path, None
    return trimmed_path, trimmed_path


@contextmanager
def pushd(path: Path):
    original_cwd = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(original_cwd)


# 单次请求允许携带的术语条数上限。客户端的读音表通常只下发当前文本命中的几条，
# 这里保留一个硬上限，避免调用方把整本词典塞进请求。
MAX_REQUEST_GLOSSARY_TERMS = 200

# 术语表是引擎 TextNormalizer 上的实例属性，注入期间必须独占，否则并发请求会互相污染。
_GLOSSARY_LOCK = threading.Lock()


def normalize_request_glossary(raw):
    """把请求级术语表规整成引擎可用的 {"术语": "读法"} 结构。

    接受两种值：直接给读法字符串，或 {"zh": ..., "en": ...} 的官方 glossary.yaml 结构。
    服务端不持久化任何词表：这里只做一次性的清洗与裁剪，合并在本次请求内完成。
    读法必须是能直接念出的文字或带声调数字的拼音（如 "CHONG2QING4"），引擎不做二次解析。
    """
    if not isinstance(raw, dict):
        return {}
    normalized = {}
    for term, value in raw.items():
        if not isinstance(term, str):
            continue
        term_text = term.strip()
        if not term_text:
            continue
        if isinstance(value, str):
            replacement = value.strip()
            if replacement:
                normalized[term_text] = replacement
        elif isinstance(value, dict):
            entry = {
                str(lang).strip(): text.strip()
                for lang, text in value.items()
                if isinstance(lang, str) and isinstance(text, str) and text.strip()
            }
            if entry:
                normalized[term_text] = entry
        if len(normalized) >= MAX_REQUEST_GLOSSARY_TERMS:
            break
    return normalized


@contextmanager
def request_glossary(tts, glossary):
    """在本次 infer 期间挂上请求级术语表，结束后完整还原。

    引擎在文本归一化阶段用 normalizer.term_glossary 做替换，替换结果可以是汉字，
    也可以是带声调数字的拼音。注入不改官方仓库代码，只临时替换这个字典。
    """
    if not glossary:
        yield
        return
    with _GLOSSARY_LOCK:
        normalizer = getattr(tts, "normalizer", None)
        previous = getattr(normalizer, "term_glossary", None)
        if normalizer is None or previous is None:
            yield
            return
        merged = dict(previous)
        merged.update(glossary)
        normalizer.term_glossary = merged
        try:
            yield
        finally:
            normalizer.term_glossary = previous


class IndexTTSHandler:
    def __init__(self, test_mode: bool = False):
        self.test_mode = test_mode
        self.tts = None
        self.ready = False
        self.last_error = None
        self.runtime_tuning: dict = {}
        profile_dir = os.environ.get("INDEXTTS_PROFILE_DIR")
        self.profile_store = ProfileStore(
            Path(profile_dir) if profile_dir else ROOT_DIR / "services" / "index-tts-service" / "data" / "profiles"
        )
        output_dir = os.environ.get("INDEXTTS_OUTPUT_DIR")
        self.output_dir = Path(output_dir) if output_dir else ROOT_DIR / "models" / "index-tts" / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)

    async def startup(self):
        # ready 只表示“权重已加载、可直接推理”。目录存在只说明具备加载条件，不代表模型可用；
        # 必须等 _ensure_tts() 真正加载成功后才置 True（_ensure_tts 内已有对应赋值）。
        self.ready = False
        if self.test_mode:
            self.ready = True
            return
        if not (INDEXTTS_REPO_DIR.exists() and INDEXTTS_MODEL_DIR.exists()):
            self.last_error = "IndexTTS repository or checkpoints directory is missing"
            return
        try:
            if env_flag("INDEXTTS_PRELOAD_ON_STARTUP", False):
                self._ensure_tts()
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise

    async def warmup(self):
        if self.test_mode:
            return {"status": "ok", "mode": "test"}
        try:
            self._ensure_tts()
            self.ready = True
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise
        return {"status": "ready", "model": "IndexTTS2"}

    async def health(self):
        payload = HealthResponse(status="ok", model="IndexTTS2", version="local").model_dump()
        payload["ready"] = self.ready
        if self.last_error:
            payload["last_error"] = self.last_error
        return payload

    async def clone(self, request, audio):
        profile = await self.profile_store.create(request, audio)
        return CloneResponse(
            voice_id=profile["voice_id"],
            status="ready",
            name=profile["name"],
            metadata={
                "language": profile["language"],
                "reference_audio": profile["reference_audio"],
                "reference_text": profile["reference_text"],
                "emotion": profile["emotion"],
            },
        ).model_dump()

    async def clone_status(self, task_id: str):
        profile = self.profile_store.load(task_id)
        if profile is None:
            raise ValueError("unknown voice_id")
        return CloneStatusResponse(
            task_id=task_id,
            status="ready",
            voice_id=profile["voice_id"],
            name=profile.get("name"),
            metadata={"reference_audio": profile.get("reference_audio")},
        ).model_dump()

    async def list_voices(self, language=None, page=1, page_size=100):
        # 不再发布 "index-default" 这类占位音色：IndexTTS 是零样本克隆模型，
        # 音色只能来自 /v1/clone 写入的档案，占位条目会误导客户端以为可以免参考音频合成。
        voices: list[Voice] = []
        for profile in self.profile_store.list():
            if language and profile.get("language") and profile["language"] != language:
                continue
            voices.append(
                Voice(
                    voice_id=profile["voice_id"],
                    name=profile.get("name") or profile["voice_id"],
                    language=[profile.get("language") or "zh"],
                    description="IndexTTS cloned voice profile backed by reference audio",
                    tags=["clone", "reference"],
                    metadata={
                        "reference_audio": profile.get("reference_audio"),
                        "reference_text": profile.get("reference_text"),
                        "emotion": profile.get("emotion"),
                    },
                )
            )
        return VoicesResponse(voices=voices, total=len(voices), page=page, page_size=page_size).model_dump()

    def _ensure_tts(self):
        if self.test_mode:
            return None
        if self.tts is None:
            from indextts.infer_v2 import IndexTTS2

            # 上游模块 import 时把 HF_HUB_CACHE 改成了相对路径，加载权重前重新固定。
            pin_huggingface_cache()

            with pushd(INDEXTTS_REPO_DIR):
                self.tts = IndexTTS2(
                    cfg_path=str(INDEXTTS_MODEL_DIR / "config.yaml"),
                    model_dir=str(INDEXTTS_MODEL_DIR),
                    use_fp16=env_flag("INDEXTTS_USE_FP16", True),
                    use_cuda_kernel=env_flag("INDEXTTS_USE_CUDA_KERNEL", False),
                    use_deepspeed=env_flag("INDEXTTS_USE_DEEPSPEED", False),
                    use_accel=env_flag("INDEXTTS_USE_ACCEL", False),
                    use_torch_compile=env_flag("INDEXTTS_USE_TORCH_COMPILE", False),
                    device=os.environ.get("INDEXTTS_DEVICE") or None,
                )
            self._release_emotion_classifier()
            self.runtime_tuning = apply_runtime_tuning(self.tts)
            # 打印实际生效的档位，便于现场排查“配置了但没生效”的情况
            print(f">> runtime tuning: {self.runtime_tuning}", flush=True)
            self.ready = True
            self.last_error = None
        return self.tts

    def _release_emotion_classifier(self):
        """按显存档位决定是否把 Qwen 情感分类模型移出显存。

        官方 IndexTTS2 构造时通过 device_map="auto" 无条件把该模型（约 1.1GB）载入显存，
        但它只在 use_emo_text（文本描述情感）时才参与推理，本服务不传 emo_text。
        8GB 及以上显卡放得下，保持官方原样；6GB 显卡上它和语义编码器合计 5.15GB 常驻会溢出，
        必须搬走（档位定义见 app/runtime_tuning.py）。
        INDEXTTS_KEEP_EMOTION_MODEL_ON_GPU 显式设置时优先。
        """
        # 搬运细节（摘 accelerate hook、清 hf_device_map、回收缓存）都在
        # runtime_tuning.offload_emotion_model 里，失败会打印原因而不是静默吞掉。
        offload_emotion_model(self.tts)

    async def synthesize(self, request, reference_audio=None, reference_text=None):
        profile = None
        has_ref = (request.parameters.reference_audio or
                   reference_audio is not None)

        if has_ref:
            profile = None
        elif request.voice_id != "index-default":
            profile = self.profile_store.load(request.voice_id)
            if profile is None:
                raise ValueError("unknown voice_id")

        ref_audio_path = request.parameters.reference_audio or (profile or {}).get("reference_audio")
        cleanup_path = None
        emotion_cleanup_path = None
        emotion_audio_path = request.parameters.extra.get("emotion_reference_audio")
        emotion_reference_audio = request.parameters.extra.get("_emotion_reference_audio_upload")
        if reference_audio is not None:
            suffix = Path(reference_audio.filename or "").suffix or ".wav"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_ref:
                temp_ref.write(await reference_audio.read())
                ref_audio_path = temp_ref.name
                cleanup_path = temp_ref.name
        if emotion_reference_audio is not None:
            suffix = Path(emotion_reference_audio.filename or "").suffix or ".wav"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_emo:
                temp_emo.write(await emotion_reference_audio.read())
                emotion_audio_path = temp_emo.name
                emotion_cleanup_path = temp_emo.name

        if not ref_audio_path:
            raise ValueError("IndexTTS requires reference audio")

        if request.output.format != "wav":
            raise ValueError("unsupported format")

        if self.test_mode:
            headers = {"X-Audio-Duration": "1.0"}
            if ref_audio_path:
                headers["X-Debug-Reference-Audio"] = str(ref_audio_path)
            if emotion_audio_path:
                headers["X-Debug-Emotion-Reference-Audio"] = str(emotion_audio_path)
            if reference_text or request.parameters.reference_text or (profile or {}).get("reference_text"):
                headers["X-Debug-Reference-Text-Length"] = str(
                    len(reference_text or request.parameters.reference_text or (profile or {}).get("reference_text") or "")
                )
            return {"content": b"RIFF", "content_type": "audio/wav", "headers": headers}

        max_reference_seconds = resolve_max_reference_seconds()
        ref_audio_path, ref_trim_cleanup = limit_reference_audio(ref_audio_path, max_reference_seconds)
        if emotion_audio_path:
            emotion_audio_path, emotion_trim_cleanup = limit_reference_audio(
                emotion_audio_path, max_reference_seconds
            )
        else:
            emotion_trim_cleanup = None

        tts = self._ensure_tts()
        with tempfile.NamedTemporaryFile(suffix=".wav", dir=self.output_dir, delete=False) as temp_output:
            output_path = temp_output.name

        try:
            extra = dict(request.parameters.extra)
            # 过滤内部/引擎不识别的字段，不传给 infer()
            for k in ("emotion_reference_audio", "_emotion_reference_audio_upload",
                      "emotion_reference_audio_upload_name",
                      "text_split_method"):  # 引擎级配置，暂未在 infer 中使用
                extra.pop(k, None)

            # 情感参数翻译：预设标签 / 文本描述 → 引擎的 emo_vector / use_emo_text
            emotion = resolve_emotion_controls(
                request.parameters,
                extra,
                has_emotion_reference=emotion_audio_path is not None,
            )
            for k in ("emo_vector", "use_emo_text", "emo_text", "emo_alpha"):
                extra.pop(k, None)

            # 请求级术语表：随请求下发，服务端不落盘；必须先从 extra 取出，
            # 否则会被 **extra 当成生成参数传给 GPT。
            glossary = normalize_request_glossary(extra.pop("glossary", None))

            # 引擎把 repetition_penalty 交给 transformers 的
            # RepetitionPenaltyLogitsProcessor，而它用 isinstance(penalty, float) 校验；
            # 客户端 JSON 里的 10 反序列化后是 int，直接透传会抛
            # "`penalty` has to be a strictly positive float, but is 10"。
            # JSON 无法区分 10 与 10.0，只能在服务端统一转成 float。
            if extra.get("repetition_penalty") is not None:
                extra["repetition_penalty"] = float(extra["repetition_penalty"])

            with pushd(INDEXTTS_REPO_DIR):
                with request_glossary(tts, glossary):
                    tts.infer(
                        spk_audio_prompt=str(ref_audio_path),
                        text=request.text,
                        output_path=output_path,
                        emo_audio_prompt=str(emotion_audio_path) if emotion_audio_path else None,
                        emo_alpha=emotion["emo_alpha"],
                        emo_vector=emotion["emo_vector"],
                        use_emo_text=emotion["use_emo_text"],
                        emo_text=emotion["emo_text"],
                        use_random=bool(extra.pop("use_random", False)),
                        interval_silence=int(extra.pop("interval_silence", 200)),
                        max_text_tokens_per_segment=int(extra.pop("max_text_tokens_per_segment", 120)),
                        verbose=bool(extra.pop("verbose", False)),
                        **extra,
                    )
            # 语速/音高/音量：模型 infer() 不消费这三项，按请求做显式音频后处理
            postprocess_settings = postprocess.resolve_postprocess(request.parameters)
            if postprocess_settings is not None:
                postprocess.apply_to_file(output_path, postprocess_settings)
            content = Path(output_path).read_bytes()
        finally:
            for temp_path in (cleanup_path, emotion_cleanup_path, ref_trim_cleanup, emotion_trim_cleanup):
                if temp_path and Path(temp_path).exists():
                    os.unlink(temp_path)

        return {
            "content": content,
            "content_type": "audio/wav",
            "headers": {
                "X-Emotion-Source": emotion["source"],
                **(
                    {"X-Audio-Postprocess": json.dumps(postprocess_settings.as_dict())}
                    if postprocess_settings is not None
                    else {}
                ),
            },
        }
