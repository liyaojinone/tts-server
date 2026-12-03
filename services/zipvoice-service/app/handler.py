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


ROOT_DIR = Path(__file__).resolve().parents[3]
ZIPVOICE_REPO_DIR = Path(os.environ.get("ZIPVOICE_REPO_DIR", ROOT_DIR / "models" / "zipvoice" / "repo"))
ZIPVOICE_MODEL_DIR = Path(
    os.environ.get("ZIPVOICE_MODEL_DIR", ROOT_DIR / "models" / "zipvoice" / "checkpoints")
)
ZIPVOICE_VOCODER_DIR = Path(
    os.environ.get("ZIPVOICE_VOCODER_DIR", ROOT_DIR / "models" / "zipvoice" / "vocos-24khz")
)
ZIPVOICE_HF_HOME = ROOT_DIR / "models" / "zipvoice" / "hf-home"
ZIPVOICE_HF_HUB_CACHE = ZIPVOICE_HF_HOME / "hub"

if str(ZIPVOICE_REPO_DIR) not in sys.path:
    sys.path.insert(0, str(ZIPVOICE_REPO_DIR))

os.environ.setdefault("HF_HOME", str(ZIPVOICE_HF_HOME))
os.environ.setdefault("HF_HUB_CACHE", str(ZIPVOICE_HF_HUB_CACHE))
os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(ZIPVOICE_HF_HUB_CACHE))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault(
    "PYTORCH_CUDA_ALLOC_CONF",
    "garbage_collection_threshold:0.85,max_split_size_mb:128",
)


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def persist_uploaded_reference(raw_bytes: bytes, suffix: str, cache_dir: Path) -> str:
    """按上传音频内容 SHA-256 写入稳定缓存路径，避免每次新建随机临时文件。"""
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


@contextmanager
def pushd(path: Path):
    original_cwd = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(original_cwd)


class ZipVoiceHandler:
    def __init__(self, test_mode: bool = False):
        self.test_mode = test_mode
        self.bundle = None
        self.ready = False
        self.last_error = None
        profile_dir = os.environ.get("ZIPVOICE_PROFILE_DIR")
        self.profile_store = ProfileStore(
            Path(profile_dir) if profile_dir else ROOT_DIR / "services" / "zipvoice-service" / "data" / "profiles"
        )
        output_dir = os.environ.get("ZIPVOICE_OUTPUT_DIR")
        self.output_dir = Path(output_dir) if output_dir else ROOT_DIR / "models" / "zipvoice" / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ref_cache_dir = self.output_dir / ".ref-cache"

    async def startup(self):
        self.ready = False
        if self.test_mode:
            self.ready = True
            return
        if not (ZIPVOICE_REPO_DIR.exists() and ZIPVOICE_MODEL_DIR.exists()):
            self.last_error = "ZipVoice repository or checkpoints directory is missing"
            return
        try:
            if env_flag("ZIPVOICE_PRELOAD_ON_STARTUP", False):
                self._ensure_bundle()
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise

    async def warmup(self):
        if self.test_mode:
            return {"status": "ok", "mode": "test"}
        try:
            self._ensure_bundle()
            self.ready = True
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise
        return {"status": "ready", "model": "ZipVoice Distill"}

    async def health(self):
        payload = HealthResponse(status="ok", model="ZipVoice Distill", version="local").model_dump()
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
                    description="ZipVoice Distill cloned voice profile backed by reference audio",
                    tags=["clone", "reference"],
                    metadata={
                        "reference_audio": profile.get("reference_audio"),
                        "reference_text": profile.get("reference_text"),
                        "emotion": profile.get("emotion"),
                    },
                )
            )
        return VoicesResponse(voices=voices, total=len(voices), page=page, page_size=page_size).model_dump()

    def _resolve_model_files(self) -> tuple[Path, Path, Path]:
        # 兼容 checkpoints 根目录或 checkpoints/zipvoice_distill 子目录布局
        candidates = [
            ZIPVOICE_MODEL_DIR / "zipvoice_distill",
            ZIPVOICE_MODEL_DIR,
        ]
        for base in candidates:
            cfg = base / "model.json"
            ckpt = base / "model.pt"
            tokens = base / "tokens.txt"
            if cfg.exists() and ckpt.exists() and tokens.exists():
                return cfg, ckpt, tokens
        raise FileNotFoundError(
            f"ZipVoice Distill files (model.json / model.pt / tokens.txt) not found in {ZIPVOICE_MODEL_DIR}"
        )

    def _ensure_bundle(self):
        if self.test_mode:
            return None
        if self.bundle is None:
            import torch
            from zipvoice.bin.infer_zipvoice import get_vocoder
            from zipvoice.models.zipvoice_distill import ZipVoiceDistill
            from zipvoice.tokenizer.tokenizer import EmiliaTokenizer
            from zipvoice.utils.checkpoint import load_checkpoint
            from zipvoice.utils.feature import VocosFbank

            device = torch.device(
                os.environ.get("ZIPVOICE_DEVICE") or ("cuda" if torch.cuda.is_available() else "cpu")
            )
            cfg_path, ckpt_path, tokens_path = self._resolve_model_files()
            model_config = json.loads(cfg_path.read_text(encoding="utf-8"))
            tokenizer = EmiliaTokenizer(token_file=str(tokens_path))
            tokenizer_config = {"vocab_size": tokenizer.vocab_size, "pad_id": tokenizer.pad_id}

            model = ZipVoiceDistill(**model_config["model"], **tokenizer_config)
            load_checkpoint(filename=str(ckpt_path), model=model, strict=True)
            model = model.to(device).eval()

            vocoder_arg = str(ZIPVOICE_VOCODER_DIR) if ZIPVOICE_VOCODER_DIR.exists() else None
            vocoder = get_vocoder(vocoder_arg).to(device).eval()
            feature_extractor = VocosFbank()
            sampling_rate = int(model_config.get("feature", {}).get("sampling_rate", 24000))

            self.bundle = {
                "model": model,
                "vocoder": vocoder,
                "tokenizer": tokenizer,
                "feature_extractor": feature_extractor,
                "device": device,
                "sampling_rate": sampling_rate,
            }
            self.ready = True
            self.last_error = None
        return self.bundle

    async def synthesize(self, request, reference_audio=None, reference_text=None):
        profile = None
        has_ref = request.parameters.reference_audio or reference_audio is not None
        if not has_ref and request.voice_id != "zipvoice-default":
            profile = self.profile_store.load(request.voice_id)
            if profile is None:
                raise ValueError("unknown voice_id")

        ref_audio_path = request.parameters.reference_audio or (profile or {}).get("reference_audio")
        resolved_ref_text = (
            reference_text
            or request.parameters.reference_text
            or (profile or {}).get("reference_text")
            or ""
        )
        if reference_audio is not None:
            suffix = Path(reference_audio.filename or "").suffix or ".wav"
            raw_ref = await reference_audio.read()
            ref_audio_path = persist_uploaded_reference(raw_ref, suffix, self.ref_cache_dir)

        if not ref_audio_path:
            raise ValueError("ZipVoice Distill requires reference audio")

        if request.output.format != "wav":
            raise ValueError("unsupported format")

        if self.test_mode:
            return {
                "content": b"RIFF",
                "content_type": "audio/wav",
                "headers": {
                    "X-Audio-Duration": "1.0",
                    "X-Debug-Reference-Audio": str(ref_audio_path),
                },
            }

        import torch
        import soundfile as sf
        from zipvoice.bin.infer_zipvoice import generate_sentence

        bundle = self._ensure_bundle()
        extra = dict(request.parameters.extra or {})
        num_step = int(extra.pop("num_step", 4))
        guidance_scale = float(extra.pop("guidance_scale", 1.0))
        t_shift = float(extra.pop("t_shift", 0.5))
        target_rms = float(extra.pop("target_rms", 0.1))
        feat_scale = float(extra.pop("feat_scale", 0.1))
        speed = float(request.parameters.speed or 1.0)
        max_duration = float(extra.pop("max_duration", 100.0))

        with tempfile.NamedTemporaryFile(suffix=".wav", dir=self.output_dir, delete=False) as temp_out:
            output_path = temp_out.name

        try:
            with pushd(ZIPVOICE_REPO_DIR):
                with torch.inference_mode():
                    generate_sentence(
                        save_path=output_path,
                        prompt_text=resolved_ref_text,
                        prompt_wav=str(ref_audio_path),
                        text=request.text,
                        model=bundle["model"],
                        vocoder=bundle["vocoder"],
                        tokenizer=bundle["tokenizer"],
                        feature_extractor=bundle["feature_extractor"],
                        device=bundle["device"],
                        num_step=num_step,
                        guidance_scale=guidance_scale,
                        speed=speed,
                        t_shift=t_shift,
                        target_rms=target_rms,
                        feat_scale=feat_scale,
                        sampling_rate=bundle["sampling_rate"],
                        max_duration=max_duration,
                        remove_long_sil=bool(extra.pop("remove_long_sil", False)),
                    )
            data, sr = sf.read(output_path, dtype="float32")
            duration = float(len(data)) / float(sr) if sr else 0.0
            import io
            buf = io.BytesIO()
            sf.write(buf, data, sr, format="WAV", subtype="PCM_16")
            content = buf.getvalue()
        finally:
            if Path(output_path).exists():
                os.unlink(output_path)

        return {
            "content": content,
            "content_type": "audio/wav",
            "headers": {
                "X-Audio-Duration": f"{duration:.3f}",
            },
        }
