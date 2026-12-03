from collections import OrderedDict
import hashlib
import io
import os
from pathlib import Path
import threading

from bobogen_protocol.models import CloneResponse, CloneStatusResponse, HealthResponse, Voice, VoicesResponse
from bobogen_service_kit.profiles import ProfileStore


ROOT_DIR = Path(__file__).resolve().parents[3]
QWEN3_TTS_MODEL_DIR = Path(
    os.environ.get("QWEN3_TTS_MODEL_DIR", ROOT_DIR / "models" / "qwen3-tts" / "checkpoints")
)
QWEN3_TTS_HF_HOME = ROOT_DIR / "models" / "qwen3-tts" / "hf-home"
QWEN3_TTS_HF_HUB_CACHE = QWEN3_TTS_HF_HOME / "hub"

os.environ.setdefault("HF_HOME", str(QWEN3_TTS_HF_HOME))
os.environ.setdefault("HF_HUB_CACHE", str(QWEN3_TTS_HF_HUB_CACHE))
os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(QWEN3_TTS_HF_HUB_CACHE))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault(
    "PYTORCH_CUDA_ALLOC_CONF",
    "garbage_collection_threshold:0.85,max_split_size_mb:128",
)


LANGUAGE_MAP = {
    "zh": "Chinese",
    "cn": "Chinese",
    "cmn": "Chinese",
    "yue": "Chinese",
    "chinese": "Chinese",
    "en": "English",
    "english": "English",
    "ja": "Japanese",
    "jp": "Japanese",
    "japanese": "Japanese",
    "ko": "Korean",
    "kr": "Korean",
    "korean": "Korean",
    "de": "German",
    "german": "German",
    "fr": "French",
    "french": "French",
    "ru": "Russian",
    "russian": "Russian",
    "pt": "Portuguese",
    "portuguese": "Portuguese",
    "es": "Spanish",
    "spanish": "Spanish",
    "it": "Italian",
    "italian": "Italian",
}


def resolve_qwen_language(language: str | None) -> str:
    if not language:
        return "Chinese"
    code = language.strip().lower().replace("_", "-")
    if code in LANGUAGE_MAP:
        return LANGUAGE_MAP[code]
    primary = code.split("-")[0]
    return LANGUAGE_MAP.get(primary, "Auto")


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def persist_uploaded_reference(raw_bytes: bytes, suffix: str, cache_dir: Path) -> str:
    """按上传音频内容 SHA-256 写入稳定缓存路径，确保同参考音频能命中说话人特征缓存。"""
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


def _has_flash_attn() -> bool:
    try:
        import flash_attn  # noqa: F401
        return True
    except Exception:
        return False


class Qwen3TTSHandler:
    def __init__(self, test_mode: bool = False):
        self.test_mode = test_mode
        self.model = None
        self.ready = False
        self.last_error = None
        self._prompt_cache: OrderedDict[tuple[str, str, bool], object] = OrderedDict()
        self._prompt_cache_max = int(os.environ.get("QWEN3_TTS_PROMPT_CACHE_SIZE", "16"))
        profile_dir = os.environ.get("QWEN3_TTS_PROFILE_DIR")
        self.profile_store = ProfileStore(
            Path(profile_dir) if profile_dir else ROOT_DIR / "services" / "qwen3-tts-service" / "data" / "profiles"
        )
        output_dir = os.environ.get("QWEN3_TTS_OUTPUT_DIR")
        self.output_dir = Path(output_dir) if output_dir else ROOT_DIR / "models" / "qwen3-tts" / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ref_cache_dir = self.output_dir / ".ref-cache"

    async def startup(self):
        self.ready = False
        if self.test_mode:
            self.ready = True
            return
        if not QWEN3_TTS_MODEL_DIR.exists():
            self.last_error = f"Qwen3-TTS checkpoints directory is missing: {QWEN3_TTS_MODEL_DIR}"
            return
        try:
            if env_flag("QWEN3_TTS_PRELOAD_ON_STARTUP", False):
                self._ensure_model()
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise

    async def warmup(self):
        if self.test_mode:
            return {"status": "ok", "mode": "test"}
        try:
            self._ensure_model()
            self.ready = True
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise
        return {"status": "ready", "model": "Qwen3-TTS 0.6B"}

    async def health(self):
        payload = HealthResponse(status="ok", model="Qwen3-TTS 0.6B", version="local").model_dump()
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
                    description="Qwen3-TTS 0.6B cloned voice profile backed by reference audio",
                    tags=["clone", "reference"],
                    metadata={
                        "reference_audio": profile.get("reference_audio"),
                        "reference_text": profile.get("reference_text"),
                        "emotion": profile.get("emotion"),
                    },
                )
            )
        return VoicesResponse(voices=voices, total=len(voices), page=page, page_size=page_size).model_dump()

    def _ensure_model(self):
        if self.test_mode:
            return None
        if self.model is None:
            import torch
            from qwen_tts import Qwen3TTSModel

            device = os.environ.get("QWEN3_TTS_DEVICE") or ("cuda:0" if torch.cuda.is_available() else "cpu")
            dtype = torch.bfloat16 if (device.startswith("cuda") and env_flag("QWEN3_TTS_USE_BF16", True)) else torch.float32
            attn_impl = "flash_attention_2" if (device.startswith("cuda") and _has_flash_attn()) else "sdpa"
            self.model = Qwen3TTSModel.from_pretrained(
                str(QWEN3_TTS_MODEL_DIR),
                device_map=device,
                dtype=dtype,
                attn_implementation=attn_impl,
            )
            self.ready = True
            self.last_error = None
        return self.model

    def _get_or_create_prompt(self, model, ref_audio: str, ref_text: str | None, x_vector_only: bool):
        key = (ref_audio, ref_text or "", x_vector_only)
        if key in self._prompt_cache:
            self._prompt_cache.move_to_end(key)
            return self._prompt_cache[key]
        if hasattr(model, "create_voice_clone_prompt"):
            prompt = model.create_voice_clone_prompt(
                ref_audio=ref_audio,
                ref_text=ref_text if not x_vector_only else None,
                x_vector_only_mode=x_vector_only,
            )
            self._prompt_cache[key] = prompt
            self._prompt_cache.move_to_end(key)
            while len(self._prompt_cache) > max(1, self._prompt_cache_max):
                self._prompt_cache.popitem(last=False)
            return prompt
        return None

    async def synthesize(self, request, reference_audio=None, reference_text=None):
        profile = None
        has_ref = request.parameters.reference_audio or reference_audio is not None
        if not has_ref and request.voice_id != "qwen3-default":
            profile = self.profile_store.load(request.voice_id)
            if profile is None:
                raise ValueError("unknown voice_id")

        ref_audio_path = request.parameters.reference_audio or (profile or {}).get("reference_audio")
        resolved_ref_text = (
            reference_text
            or request.parameters.reference_text
            or (profile or {}).get("reference_text")
        )
        if reference_audio is not None:
            suffix = Path(reference_audio.filename or "").suffix or ".wav"
            raw_ref = await reference_audio.read()
            ref_audio_path = persist_uploaded_reference(raw_ref, suffix, self.ref_cache_dir)

        if not ref_audio_path:
            raise ValueError("Qwen3-TTS Base requires reference audio")

        if request.output.format != "wav":
            raise ValueError("unsupported format")

        lang = resolve_qwen_language(request.language or (profile or {}).get("language"))

        if self.test_mode:
            return {
                "content": b"RIFF",
                "content_type": "audio/wav",
                "headers": {
                    "X-Audio-Duration": "1.0",
                    "X-Qwen3TTS-Lang": lang,
                    "X-Debug-Reference-Audio": str(ref_audio_path),
                },
            }

        import soundfile as sf

        model = self._ensure_model()
        extra = dict(request.parameters.extra or {})
        x_vector_only = bool(extra.pop("x_vector_only_mode", not bool((resolved_ref_text or "").strip())))
        max_new_tokens = int(extra.pop("max_new_tokens", 2048))
        temperature = float(extra.pop("temperature", 0.9))
        top_p = float(extra.pop("top_p", 1.0))
        top_k = int(extra.pop("top_k", 50))
        repetition_penalty = float(extra.pop("repetition_penalty", 1.05))
        do_sample = bool(extra.pop("do_sample", True))

        gen_kwargs = {
            "max_new_tokens": max_new_tokens,
            "do_sample": do_sample,
            "temperature": temperature,
            "top_p": top_p,
            "top_k": top_k,
            "repetition_penalty": repetition_penalty,
        }

        voice_clone_prompt = self._get_or_create_prompt(model, str(ref_audio_path), resolved_ref_text, x_vector_only)
        if voice_clone_prompt is not None:
            wavs, sr = model.generate_voice_clone(
                text=request.text,
                language=lang,
                voice_clone_prompt=voice_clone_prompt,
                **gen_kwargs,
            )
        else:
            wavs, sr = model.generate_voice_clone(
                text=request.text,
                language=lang,
                ref_audio=str(ref_audio_path),
                ref_text=resolved_ref_text if not x_vector_only else None,
                x_vector_only_mode=x_vector_only,
                **gen_kwargs,
            )

        wav = wavs[0]
        duration = float(len(wav)) / float(sr) if sr else 0.0
        buf = io.BytesIO()
        sf.write(buf, wav, sr, format="WAV", subtype="PCM_16")
        return {
            "content": buf.getvalue(),
            "content_type": "audio/wav",
            "headers": {
                "X-Audio-Duration": f"{duration:.3f}",
                "X-Qwen3TTS-Lang": lang,
            },
        }
