from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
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
INDEXTTS_REPO_DIR = Path(os.environ.get("INDEXTTS_25_REPO_DIR", ROOT_DIR / "models" / "index-tts-2_5" / "repo"))
INDEXTTS_MODEL_DIR = Path(os.environ.get("INDEXTTS_25_MODEL_DIR", ROOT_DIR / "models" / "index-tts-2_5" / "checkpoints"))

if str(INDEXTTS_REPO_DIR) not in sys.path:
    sys.path.insert(0, str(INDEXTTS_REPO_DIR))

INDEXTTS_HF_HOME = ROOT_DIR / "models" / "index-tts-2_5" / "hf-home"
INDEXTTS_HF_HUB_CACHE = INDEXTTS_HF_HOME / "hub"

os.environ["HF_HOME"] = str(INDEXTTS_HF_HOME)
os.environ["HF_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
os.environ["HUGGINGFACE_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import huggingface_hub.constants as _HF_CONSTANTS  # noqa: E402


def pin_huggingface_cache() -> None:
    os.environ["HF_HOME"] = str(INDEXTTS_HF_HOME)
    os.environ["HF_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
    os.environ["HUGGINGFACE_HUB_CACHE"] = str(INDEXTTS_HF_HUB_CACHE)
    _HF_CONSTANTS.HF_HOME = str(INDEXTTS_HF_HOME)
    _HF_CONSTANTS.HF_HUB_CACHE = str(INDEXTTS_HF_HUB_CACHE)


pin_huggingface_cache()

SUPPORTED_LANGS = {"ZH", "EN", "JA", "ES", "AR"}


def resolve_lang(language: str | None) -> str:
    """将统一协议中的语言代码规范为 IndexTTS-2.5 支持的 lang 枚举。"""
    if not language:
        return "ZH"
    code = language.strip().upper().replace("_", "-")
    primary = code.split("-")[0]
    if primary in SUPPORTED_LANGS:
        return primary
    if primary in {"CN", "YUE", "CMN"}:
        return "ZH"
    if primary == "JP":
        return "JA"
    return "ZH"


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DEFAULT_MAX_REFERENCE_SECONDS = 8.0

QWEN_EMO_DIR_NAME = "qwen0.6bemo4-merge"


def qwen_emotion_dir() -> Path:
    return INDEXTTS_MODEL_DIR / QWEN_EMO_DIR_NAME


def qwen_emotion_weights_present() -> bool:
    """检查提示词情绪模式依赖的 QwenEmotion 权重是否完整可用。"""
    model_dir = qwen_emotion_dir()
    if not model_dir.is_dir():
        return False
    if not (model_dir / "config.json").is_file():
        return False
    return (model_dir / "model.safetensors").is_file() or (model_dir / "pytorch_model.bin").is_file()


def resolve_max_reference_seconds() -> float:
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


def persist_uploaded_reference(raw_bytes: bytes, suffix: str, cache_dir: Path) -> str:
    """按上传音频内容的 SHA-256 写入稳定缓存路径，确保同参考音频能命中底层特征缓存。"""
    safe_suffix = suffix if suffix and suffix.startswith(".") and len(suffix) <= 10 else ".wav"
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"upload_{digest}{safe_suffix}"
    if not target.exists() or target.stat().st_size != len(raw_bytes):
        tmp = cache_dir / f".upload_{digest}_{os.getpid()}_{threading.get_ident()}{safe_suffix}"
        try:
            tmp.write_bytes(raw_bytes)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return str(target)


def limit_reference_audio(path, max_seconds, cache_dir: Path | None = None):
    """把参考音频裁剪到 max_seconds 以内，返回 (使用的路径, 待清理的临时路径)。

    提供 cache_dir 时，按原文件路径 + mtime + size + 上限生成稳定缓存文件，
    保证同音色连续合成能命中底层 infer_v2_5 的 cache_spk_audio_prompt 缓存。
    """
    if not path or max_seconds <= 0:
        return path, None

    duration = _soundfile_duration(path)
    if duration is not None and duration <= max_seconds:
        return path, None

    src_path = Path(path)
    cached_target = None
    if cache_dir is not None and src_path.exists():
        stat = src_path.stat()
        key = f"{src_path.resolve()}|{stat.st_mtime_ns}|{stat.st_size}|{max_seconds:.3f}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached_target = cache_dir / f"ref_{digest}.wav"
        if cached_target.exists():
            return str(cached_target), None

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

    if cached_target is not None:
        try:
            sf.write(str(cached_target), samples[:limit], sample_rate, subtype="PCM_16")
            return str(cached_target), None
        except Exception:
            if cached_target.exists():
                cached_target.unlink(missing_ok=True)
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


MAX_REQUEST_GLOSSARY_TERMS = 200
_GLOSSARY_LOCK = threading.Lock()


def normalize_request_glossary(raw):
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


class IndexTTS25Handler:
    def __init__(self, test_mode: bool = False):
        self.test_mode = test_mode
        self.tts = None
        self.ready = False
        self.last_error = None
        self.qwen_emotion_loaded = False
        self.runtime_tuning: dict = {}
        profile_dir = os.environ.get("INDEXTTS_25_PROFILE_DIR")
        self.profile_store = ProfileStore(
            Path(profile_dir) if profile_dir else ROOT_DIR / "services" / "index-tts-2_5-service" / "data" / "profiles"
        )
        output_dir = os.environ.get("INDEXTTS_25_OUTPUT_DIR")
        self.output_dir = Path(output_dir) if output_dir else ROOT_DIR / "models" / "index-tts-2_5" / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ref_cache_dir = self.output_dir / ".ref-cache"

    async def startup(self):
        self.ready = False
        if self.test_mode:
            self.ready = True
            return
        if not (INDEXTTS_REPO_DIR.exists() and INDEXTTS_MODEL_DIR.exists()):
            self.last_error = "IndexTTS-2.5 repository or checkpoints directory is missing"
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
        return {"status": "ready", "model": "IndexTTS-2.5"}

    async def health(self):
        payload = HealthResponse(status="ok", model="IndexTTS-2.5", version="local").model_dump()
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
        voices: list[Voice] = []
        for profile in self.profile_store.list():
            if language and profile.get("language") and profile["language"] != language:
                continue
            voices.append(
                Voice(
                    voice_id=profile["voice_id"],
                    name=profile.get("name") or profile["voice_id"],
                    language=[profile.get("language") or "zh"],
                    description="IndexTTS-2.5 cloned voice profile backed by reference audio",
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
            from indextts.infer_v2_5 import IndexTTS2

            pin_huggingface_cache()

            # 提示词情绪控制依赖 QwenEmotion；默认开启。低显存档位会在构造完成后
            # 由 offload_emotion_model 把该模型搬到 CPU，避免 6GB 显存溢出。
            want_qwen_emo = env_flag("INDEXTTS_USE_QWEN_EMO", True)
            qwen_present = qwen_emotion_weights_present()
            use_qwen_emo = want_qwen_emo and qwen_present
            if want_qwen_emo and not qwen_present:
                message = (
                    "QwenEmotion weights missing at "
                    f"{qwen_emotion_dir()}; prompt emotion mode will report an actionable error "
                    "until the model is reinstalled/repaired"
                )
                print(f">> {message}", flush=True)
            elif not want_qwen_emo:
                print(">> QwenEmotion disabled by INDEXTTS_USE_QWEN_EMO=false", flush=True)

            with pushd(INDEXTTS_REPO_DIR):
                self.tts = IndexTTS2(
                    cfg_path=str(INDEXTTS_MODEL_DIR / "config.yaml"),
                    model_dir=str(INDEXTTS_MODEL_DIR),
                    use_bf16=env_flag("INDEXTTS_USE_BF16", True),
                    use_cuda_kernel=env_flag("INDEXTTS_USE_CUDA_KERNEL", False),
                    use_deepspeed=env_flag("INDEXTTS_USE_DEEPSPEED", False),
                    use_accel=env_flag("INDEXTTS_USE_ACCEL", False),
                    use_torch_compile=env_flag("INDEXTTS_USE_TORCH_COMPILE", False),
                    use_qwen_emo=use_qwen_emo,
                    device=os.environ.get("INDEXTTS_DEVICE") or None,
                )
            self.qwen_emotion_loaded = getattr(self.tts, "qwen_emo", None) is not None
            offload_emotion_model(self.tts)
            self.runtime_tuning = apply_runtime_tuning(self.tts)
            print(f">> runtime tuning (2.5): {self.runtime_tuning}", flush=True)
            self.ready = True
            self.last_error = None
        return self.tts

    def _raise_emo_text_unavailable(self):
        if not env_flag("INDEXTTS_USE_QWEN_EMO", True):
            raise ValueError(
                "IndexTTS 2.5 提示词情绪模式需要 QwenEmotion，但当前被 INDEXTTS_USE_QWEN_EMO=false 禁用；"
                "请将其设为 true 后重启服务，或改用 emotion 标签/情感参考音频。"
            )
        raise ValueError(
            "IndexTTS 2.5 提示词情绪模式需要 QwenEmotion 权重，但本地缺少完整文件："
            f"{qwen_emotion_dir()}。请重新安装或修复 IndexTTS 2.5 模型以补齐 qwen0.6bemo4-merge，"
            "或改用 emotion 标签/情感参考音频。"
        )

    async def synthesize(self, request, reference_audio=None, reference_text=None):
        profile = None
        has_ref = request.parameters.reference_audio or reference_audio is not None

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
            raw_ref = await reference_audio.read()
            ref_audio_path = persist_uploaded_reference(raw_ref, suffix, self.ref_cache_dir)
        if emotion_reference_audio is not None:
            suffix = Path(emotion_reference_audio.filename or "").suffix or ".wav"
            raw_emo = await emotion_reference_audio.read()
            emotion_audio_path = persist_uploaded_reference(raw_emo, suffix, self.ref_cache_dir)

        if not ref_audio_path:
            raise ValueError("IndexTTS-2.5 requires reference audio")

        if request.output.format != "wav":
            raise ValueError("unsupported format")

        lang = resolve_lang(request.language or (profile or {}).get("language"))

        if self.test_mode:
            headers = {"X-Audio-Duration": "1.0", "X-IndexTTS-Lang": lang}
            if ref_audio_path:
                headers["X-Debug-Reference-Audio"] = str(ref_audio_path)
            if emotion_audio_path:
                headers["X-Debug-Emotion-Reference-Audio"] = str(emotion_audio_path)
            return {"content": b"RIFF", "content_type": "audio/wav", "headers": headers}

        max_reference_seconds = resolve_max_reference_seconds()
        same_emo_as_ref = bool(emotion_audio_path) and (
            emotion_audio_path == ref_audio_path
            or (
                Path(emotion_audio_path).exists()
                and Path(ref_audio_path).exists()
                and Path(emotion_audio_path).resolve() == Path(ref_audio_path).resolve()
            )
        )
        ref_audio_path, ref_trim_cleanup = limit_reference_audio(
            ref_audio_path, max_reference_seconds, cache_dir=self.ref_cache_dir
        )
        if emotion_audio_path:
            if same_emo_as_ref:
                emotion_audio_path = ref_audio_path
                emotion_trim_cleanup = None
            else:
                emotion_audio_path, emotion_trim_cleanup = limit_reference_audio(
                    emotion_audio_path, max_reference_seconds, cache_dir=self.ref_cache_dir
                )
        else:
            emotion_trim_cleanup = None

        tts = self._ensure_tts()
        with tempfile.NamedTemporaryFile(suffix=".wav", dir=self.output_dir, delete=False) as temp_output:
            output_path = temp_output.name

        try:
            extra = dict(request.parameters.extra)
            for k in (
                "emotion_reference_audio",
                "_emotion_reference_audio_upload",
                "emotion_reference_audio_upload_name",
                "text_split_method",
            ):
                extra.pop(k, None)

            emotion = resolve_emotion_controls(
                request.parameters,
                extra,
                has_emotion_reference=emotion_audio_path is not None,
            )
            for k in ("emo_vector", "use_emo_text", "emo_text", "emo_alpha"):
                extra.pop(k, None)

            if emotion["use_emo_text"] and getattr(tts, "qwen_emo", None) is None:
                self._raise_emo_text_unavailable()

            glossary = normalize_request_glossary(extra.pop("glossary", None))
            if extra.get("repetition_penalty") is not None:
                extra["repetition_penalty"] = float(extra["repetition_penalty"])

            duration_factor = float(extra.pop("duration_factor", 1.0))
            text_normalization = bool(extra.pop("text_normalization", True))

            try:
                with pushd(INDEXTTS_REPO_DIR):
                    with request_glossary(tts, glossary):
                        tts.infer(
                            spk_audio_prompt=str(ref_audio_path),
                            text=request.text,
                            output_path=output_path,
                            lang=lang,
                            emo_audio_prompt=str(emotion_audio_path) if emotion_audio_path else None,
                            emo_alpha=emotion["emo_alpha"],
                            emo_vector=emotion["emo_vector"],
                            use_emo_text=emotion["use_emo_text"],
                            emo_text=emotion["emo_text"],
                            use_random=bool(extra.pop("use_random", False)),
                            interval_silence=int(extra.pop("interval_silence", 200)),
                            max_text_tokens_per_segment=int(extra.pop("max_text_tokens_per_segment", 120)),
                            verbose=bool(extra.pop("verbose", False)),
                            duration_factor=duration_factor,
                            text_normalization=text_normalization,
                            **extra,
                        )
            except RuntimeError as exc:
                if "requires QwenEmotion" in str(exc):
                    self._raise_emo_text_unavailable()
                raise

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
                "X-IndexTTS-Lang": lang,
                **(
                    {"X-Audio-Postprocess": json.dumps(postprocess_settings.as_dict())}
                    if postprocess_settings is not None
                    else {}
                ),
            },
        }
