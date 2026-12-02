from pathlib import Path
import json
import os
import re
import sys
import tempfile
import time

from bobogen_protocol.models import CloneResponse, CloneStatusResponse, DesignResponse, HealthResponse, Voice, VoicesResponse
from bobogen_service_kit.profiles import ProfileStore, slugify_voice_id


ROOT_DIR = Path(__file__).resolve().parents[3]
DEFAULT_MODEL_ID = "voxcpm2"
DEFAULT_EXPECTED_ARCHITECTURE = "voxcpm2"


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def get_repo_dir() -> Path:
    return Path(os.environ.get("VOXCPM_REPO_DIR", ROOT_DIR / "models" / "voxcpm" / "repo"))


def vram_report(tag: str) -> None:
    """打印显存快照，用来区分「权重常驻」和「激活值峰值」谁把卡撑爆。"""
    try:
        import torch

        if not torch.cuda.is_available():
            return
        alloc = torch.cuda.memory_allocated() / 1024**3
        reserved = torch.cuda.memory_reserved() / 1024**3
        peak_alloc = torch.cuda.max_memory_allocated() / 1024**3
        peak_reserved = torch.cuda.max_memory_reserved() / 1024**3
        free, total = torch.cuda.mem_get_info()
    except Exception as exc:
        print(f">> vram[{tag}] unavailable: {exc}", file=sys.stderr)
        return
    print(
        f">> vram[{tag}] alloc {alloc:.2f}G reserved {reserved:.2f}G "
        f"peak {peak_alloc:.2f}/{peak_reserved:.2f}G "
        f"free {free / 1024**3:.2f}/{total / 1024**3:.2f}G",
        file=sys.stderr,
    )


def install_vae_offload(tts) -> bool:
    """
    让 AudioVAE 只在编码/解码的瞬间占用显存，token 循环期间退回内存。

    官方 _generate 的顺序固定是「编码参考音频 → 逐 token 循环 → 解码波形」，
    所以把离载点挂在 encode/decode 上就够，不需要改官方代码。6 GB 卡上这
    360 MB 正好卡在临界线上，省下来能让循环不再溢出到系统内存。
    """
    vae = getattr(tts, "audio_vae", None)
    device = getattr(tts, "device", None)
    if vae is None or str(device).split(":", 1)[0] != "cuda":
        return False

    state = {"on_gpu": True}

    def move(on_gpu: bool) -> None:
        if state["on_gpu"] == on_gpu:
            return
        vae.to(device if on_gpu else "cpu")
        state["on_gpu"] = on_gpu
        if not on_gpu:
            try:
                import torch

                torch.cuda.empty_cache()
            except Exception:
                pass

    original_encode = vae.encode
    original_decode = vae.decode

    def encode(*args, **kwargs):
        move(True)
        try:
            return original_encode(*args, **kwargs)
        finally:
            move(False)

    def decode(*args, **kwargs):
        move(True)
        try:
            return original_decode(*args, **kwargs)
        finally:
            # 必须退回内存：声音设计模式不会调用 encode，如果这里把 VAE 留在
            # 显存上，下一次请求的 token 循环就会多背 360 MB，速度掉回 1/3。
            move(False)

    vae.encode = encode
    vae.decode = decode
    move(False)
    return True


def get_model_id() -> str:
    return os.environ.get("VOXCPM_MODEL_ID", DEFAULT_MODEL_ID)


def get_expected_architecture() -> str:
    return os.environ.get("VOXCPM_EXPECTED_ARCHITECTURE", DEFAULT_EXPECTED_ARCHITECTURE).strip().lower()


def get_model_dir() -> Path:
    return Path(os.environ.get("VOXCPM_MODEL_DIR", ROOT_DIR / "models" / "voxcpm" / "checkpoints"))


def get_config_path() -> Path:
    return Path(os.environ.get("VOXCPM_CONFIG_PATH", get_model_dir() / "config.json"))


def get_model_weights_path() -> Path:
    return Path(os.environ.get("VOXCPM_MODEL_WEIGHTS_PATH", get_model_dir() / "model.safetensors"))


def get_audiovae_weights_path() -> Path:
    return Path(os.environ.get("VOXCPM_AUDIOVAE_WEIGHTS_PATH", get_model_dir() / "audiovae.pth"))


def get_tokenizer_path() -> Path:
    return Path(os.environ.get("VOXCPM_TOKENIZER_PATH", get_model_dir() / "tokenizer.json"))


def get_profile_dir() -> Path:
    return Path(
        os.environ.get(
            "VOXCPM_PROFILE_DIR",
            ROOT_DIR / "services" / "voxcpm-service" / "data" / "profiles" / get_model_id(),
        )
    )


def get_output_dir() -> Path:
    return Path(
        os.environ.get(
            "VOXCPM_OUTPUT_DIR",
            ROOT_DIR / "models" / "voxcpm" / "outputs" / get_model_id(),
        )
    )


class DesignStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def profile_path(self, voice_id: str) -> Path:
        return self.root / voice_id / "profile.json"

    def load(self, voice_id: str) -> dict | None:
        path = self.profile_path(voice_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def list(self) -> list[dict]:
        profiles = []
        for path in sorted(self.root.glob("*/profile.json")):
            profiles.append(json.loads(path.read_text(encoding="utf-8")))
        return profiles

    def create(self, request) -> dict:
        voice_id = slugify_voice_id(request.name or "voice-design")
        profile_root = self.root / voice_id
        profile_root.mkdir(parents=True, exist_ok=True)
        profile = {
            "voice_id": voice_id,
            "name": request.name or voice_id,
            "base_voice_id": request.base_voice_id or "voxcpm2-default",
            "instruction": request.parameters.get("instruction"),
            "language": request.parameters.get("language") or "zh",
            "emotion": request.parameters.get("emotion"),
            "parameters": request.parameters,
        }
        self.profile_path(voice_id).write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
        return profile


class VoxCPMHandler:
    def __init__(self, test_mode: bool = False):
        self.test_mode = test_mode
        self.model = None
        self.ready = False
        self.last_error = None
        self.model_id = get_model_id()
        self.expected_architecture = get_expected_architecture()
        self.repo_dir = get_repo_dir()
        self.model_dir = get_model_dir()
        self.config_path = get_config_path()
        self.model_weights_path = get_model_weights_path()
        self.audiovae_weights_path = get_audiovae_weights_path()
        self.tokenizer_path = get_tokenizer_path()
        self.profile_dir = get_profile_dir()
        self.output_dir = get_output_dir()
        self.clone_store = ProfileStore(self.profile_dir / "clones")
        self.design_store = DesignStore(self.profile_dir / "designs")
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _required_paths(self) -> dict[str, Path]:
        return {
            "VOXCPM_REPO_DIR": self.repo_dir,
            "VOXCPM_SOURCE_DIR": self.repo_dir / "src",
            "VOXCPM_CONFIG_PATH": self.config_path,
            "VOXCPM_MODEL_WEIGHTS_PATH": self.model_weights_path,
            "VOXCPM_AUDIOVAE_WEIGHTS_PATH": self.audiovae_weights_path,
            "VOXCPM_TOKENIZER_PATH": self.tokenizer_path,
        }

    def _validate_required_paths(self) -> None:
        missing = [f"{name}={path}" for name, path in self._required_paths().items() if not path.exists()]
        if missing:
            raise FileNotFoundError(
                f"VoxCPM {self.model_id} requires version-matched local model files: "
                + "; ".join(missing)
            )

        try:
            architecture = json.loads(self.config_path.read_text(encoding="utf-8")).get("architecture")
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"VoxCPM {self.model_id} requires a readable version-matched config: {self.config_path}"
            ) from exc

        if not isinstance(architecture, str) or architecture.strip().lower() != self.expected_architecture:
            raise ValueError(
                f"VoxCPM {self.model_id} requires architecture {self.expected_architecture!r}, "
                f"found {architecture!r} in {self.config_path}"
            )

    async def startup(self):
        # ready 只表示“权重已加载、可直接合成”。懒加载模式下进程启动成功不代表可服务，
        # 必须在 _ensure_model() 真正加载权重后才置 True（_ensure_model 内已有对应赋值）。
        self.ready = False
        if self.test_mode:
            self.ready = True
            return
        self.model_id = get_model_id()
        self.expected_architecture = get_expected_architecture()
        self.repo_dir = get_repo_dir()
        self.model_dir = get_model_dir()
        self.config_path = get_config_path()
        self.model_weights_path = get_model_weights_path()
        self.audiovae_weights_path = get_audiovae_weights_path()
        self.tokenizer_path = get_tokenizer_path()
        try:
            if env_flag("VOXCPM_PRELOAD_ON_STARTUP", False):
                self._ensure_model()
            self.last_error = None
        except Exception as exc:
            self.ready = False
            self.last_error = str(exc)
            raise

    async def health(self):
        payload = HealthResponse(status="ok", model="VoxCPM2", version=self.model_id).model_dump()
        payload["ready"] = self.ready
        if self.last_error:
            payload["last_error"] = self.last_error
        return payload

    async def warmup(self):
        if self.test_mode:
            return {"status": "ok", "mode": "test"}
        self._ensure_model()
        self.ready = True
        self.last_error = None
        return {"status": "ready", "model": "VoxCPM2", "version": self.model_id}

    async def list_voices(self, language=None, page=1, page_size=100):
        # VoxCPM2 的声音设计走 /v1/design 自己建档案，不再用 "voxcpm2-default" 占位音色。
        voices: list[Voice] = []
        for profile in self.clone_store.list():
            if language and profile.get("language") and profile["language"] != language:
                continue
            voices.append(
                Voice(
                    voice_id=profile["voice_id"],
                    name=profile.get("name") or profile["voice_id"],
                    language=[profile.get("language") or "zh"],
                    description="VoxCPM2 cloned voice profile backed by reference audio",
                    tags=["clone", "reference"],
                    metadata={
                        "reference_audio": profile.get("reference_audio"),
                        "reference_text": profile.get("reference_text"),
                        "emotion": profile.get("emotion"),
                    },
                )
            )
        for profile in self.design_store.list():
            if language and profile.get("language") and profile["language"] != language:
                continue
            voices.append(
                Voice(
                    voice_id=profile["voice_id"],
                    name=profile.get("name") or profile["voice_id"],
                    language=[profile.get("language") or "zh"],
                    description="VoxCPM2 designed voice profile backed by control instruction",
                    tags=["design", "instruction"],
                    metadata={
                        "instruction": profile.get("instruction"),
                        "emotion": profile.get("emotion"),
                    },
                )
            )
        return VoicesResponse(voices=voices, total=len(voices), page=page, page_size=page_size).model_dump()

    async def clone(self, request, audio):
        profile = await self.clone_store.create(request, audio)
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
        profile = self.clone_store.load(task_id)
        if profile is None:
            raise ValueError("unknown voice_id")
        return CloneStatusResponse(
            task_id=task_id,
            status="ready",
            voice_id=profile["voice_id"],
            name=profile.get("name"),
            metadata={"reference_audio": profile.get("reference_audio")},
        ).model_dump()

    async def design(self, request):
        profile = self.design_store.create(request)
        return DesignResponse(
            voice_id=profile["voice_id"],
            name=profile["name"],
            status="ready",
            metadata={
                "instruction": profile.get("instruction"),
                "language": profile.get("language"),
                "emotion": profile.get("emotion"),
            },
        ).model_dump()

    def _ensure_model(self):
        if self.test_mode:
            return None
        if self.model is None:
            self._validate_required_paths()
            repo_src = self.repo_dir / "src"
            if str(repo_src) not in sys.path:
                sys.path.insert(0, str(repo_src))
            from voxcpm import VoxCPM

            self.model = VoxCPM.from_pretrained(
                hf_model_id=str(self.model_dir),
                load_denoiser=env_flag("VOXCPM_LOAD_DENOISER", False),
                optimize=env_flag("VOXCPM_OPTIMIZE", False),
                local_files_only=True,
            )
            self._apply_memory_tuning()
            self.ready = True
            self.last_error = None
        return self.model

    def _apply_memory_tuning(self) -> None:
        """
        加载后的显存调优，全部作用于我们自己的包装层，不碰官方实现。

        只做一件事：把 AudioVAE 的显存占用从「常驻」改成「按需」，实测在
        6 GB 卡上把溢出从 899 MB 压到 243 MB，RTF 从 21 降到 2.8。KV 缓存
        缩短到 4096 只省 144 MB，实测 RTF 无差别，因此保持官方 8192。
        """
        vram_report("loaded")
        tts = getattr(self.model, "tts_model", None)
        if tts is None:
            return
        if env_flag("VOXCPM_OFFLOAD_VAE", True):
            enabled = install_vae_offload(tts)
            print(f">> vae offload {'enabled' if enabled else 'skipped'}", file=sys.stderr)
        vram_report("tuned")

    @staticmethod
    def _optional_int(extra: dict, key: str, default=None):
        """读取 extra 里的整数参数；None 与空字符串视为未提供。"""
        value = extra.get(key)
        if value is None or value == "":
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be an integer")

    @staticmethod
    def _optional_float(extra: dict, key: str, default=None):
        value = extra.get(key)
        if value is None or value == "":
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number")

    @staticmethod
    def _optional_bool(extra: dict, key: str, default=False) -> bool:
        value = extra.get(key)
        if value is None or value == "":
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def _resolve_generation_options(self, extra: dict) -> dict:
        """
        把 parameters.extra 里的 VoxCPM2 生成参数翻译成 generate() 实参。

        官方 core.py 的 _generate 接受 cfg_value / inference_timesteps / min_len /
        max_len / normalize / denoise / retry_badcase* / seed，这里逐个透传，
        避免出现「客户端能填、服务端丢弃」的第二类缺口。
        """
        return {
            "cfg_value": self._optional_float(extra, "cfg_value", 2.0),
            "inference_timesteps": self._optional_int(extra, "inference_timesteps", 10),
            "min_len": self._optional_int(extra, "min_len", 2),
            "max_len": self._optional_int(extra, "max_len", 4096),
            "normalize": self._optional_bool(extra, "normalize", False),
            "denoise": self._optional_bool(extra, "denoise", False),
            "retry_badcase": self._optional_bool(extra, "retry_badcase", True),
            "retry_badcase_max_times": self._optional_int(extra, "retry_badcase_max_times", 3),
            "retry_badcase_ratio_threshold": self._optional_float(extra, "retry_badcase_ratio_threshold", 6.0),
            "seed": self._optional_int(extra, "seed"),
        }

    async def synthesize(self, request, reference_audio=None, reference_text=None):
        extra = request.parameters.extra or {}
        clone_profile = None
        design_profile = None
        has_reference_audio = request.parameters.reference_audio or reference_audio is not None
        if request.voice_id != "voxcpm2-default" and not has_reference_audio:
            clone_profile = self.clone_store.load(request.voice_id)
            if clone_profile is None:
                design_profile = self.design_store.load(request.voice_id)
            if clone_profile is None and design_profile is None:
                raise ValueError("unknown voice_id")

        ref_audio_path = request.parameters.reference_audio or (clone_profile or {}).get("reference_audio")
        prompt_text = (
            reference_text
            or request.parameters.reference_text
            or (clone_profile or {}).get("reference_text")
            or extra.get("prompt_text")
        )
        prompt_text = str(prompt_text).strip() if prompt_text else None
        instruction = request.parameters.instruction or (design_profile or {}).get("instruction")
        instruction = str(instruction).strip() if instruction else ""
        language = request.language or (design_profile or {}).get("language") or (clone_profile or {}).get("language") or "zh"
        mode = "clone" if (ref_audio_path or clone_profile or reference_audio is not None) else "design"
        cleanup_path = None

        if reference_audio is not None:
            suffix = Path(reference_audio.filename or "").suffix or ".wav"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp_ref:
                temp_ref.write(await reference_audio.read())
                ref_audio_path = temp_ref.name
                cleanup_path = temp_ref.name

        if request.output.format != "wav":
            raise ValueError("unsupported format")

        options = self._resolve_generation_options(extra)
        use_prompt_as_reference = self._optional_bool(extra, "use_prompt_as_reference", False)

        # Ultimate Cloning（官方 CLI 的 --prompt-text 模式）：参考音频 + 其转写文本走续说通道。
        # 官方 app.py 在 prompt_text 模式下禁用 control，两者同时下发没有意义，直接拒绝而不是静默丢弃。
        if use_prompt_as_reference:
            if not ref_audio_path:
                raise ValueError("use_prompt_as_reference requires reference audio")
            if not prompt_text:
                raise ValueError("use_prompt_as_reference requires prompt_text")
            if instruction:
                raise ValueError("instruction cannot be combined with use_prompt_as_reference")
        elif instruction:
            # 官方 app.py 会先去掉括号再拼 (描述) 前缀，避免描述自带的括号破坏控制标记。
            instruction = re.sub(r"[()（）]", "", instruction).strip()

        if not instruction and mode == "design":
            raise ValueError("VoxCPM2 voice design requires instruction")

        warnings: list[str] = []
        model = None
        if not self.test_mode:
            model = self._ensure_model()
            # denoise 只有服务端加载了降噪模型才生效（core.py: `if denoise and self.denoiser is not None`），
            # 否则官方会静默忽略；这里用响应头显式说明，避免用户以为降噪起作用了。
            if options["denoise"] and getattr(model, "denoiser", None) is None:
                warnings.append("denoise-unavailable")

        native_sample_rate = int(getattr(getattr(model, "tts_model", None), "sample_rate", 0) or 0)
        sample_rate = native_sample_rate or int(request.output.sample_rate or 48000)
        instruction_mode = (
            "prompt-text" if use_prompt_as_reference else ("prefix" if instruction else "none")
        )

        if self.test_mode:
            headers = {
                "X-Language": language,
                "X-Sample-Rate": str(sample_rate),
                "X-Audio-Duration": "1.0",
                "X-Debug-Mode": mode,
                "X-Debug-Seed": "" if options["seed"] is None else str(options["seed"]),
                "X-Debug-Max-Len": str(options["max_len"]),
                "X-Debug-Min-Len": str(options["min_len"]),
                "X-Debug-Denoise-Requested": "1" if options["denoise"] else "0",
                "X-Debug-Instruction-Mode": instruction_mode,
            }
            if ref_audio_path:
                headers["X-Debug-Reference-Audio"] = str(ref_audio_path)
            if prompt_text:
                headers["X-Debug-Prompt-Text-Source"] = (
                    "upload"
                    if reference_text
                    else "request"
                    if request.parameters.reference_text
                    else "profile"
                    if (clone_profile or {}).get("reference_text")
                    else "extra"
                )
            if instruction:
                headers["X-Debug-Instruction-Length"] = str(len(instruction))
                headers["X-Debug-Instruction-Source"] = (
                    "request" if request.parameters.instruction else "profile" if design_profile else "request"
                )
            if warnings:
                headers["X-Warning"] = "; ".join(warnings)
            return {"content": b"RIFF", "content_type": "audio/wav", "headers": headers}

        text = request.text
        if instruction:
            text = f"({instruction}){text}"

        try:
            import torch

            torch.cuda.reset_peak_memory_stats()
        except Exception:
            pass
        vram_report("before-generate")

        started = time.perf_counter()
        wav = model.generate(
            text=text,
            prompt_wav_path=ref_audio_path if use_prompt_as_reference else None,
            prompt_text=prompt_text if use_prompt_as_reference else None,
            reference_wav_path=ref_audio_path,
            **options,
        )
        elapsed = time.perf_counter() - started

        vram_report("after-generate")
        audio_seconds = len(wav) / float(sample_rate)
        if audio_seconds > 0:
            print(
                f">> rtf {elapsed / audio_seconds:.2f} "
                f"(gen {elapsed:.1f}s / audio {audio_seconds:.1f}s)",
                file=sys.stderr,
            )

        import soundfile as sf

        with tempfile.NamedTemporaryFile(suffix=".wav", dir=self.output_dir, delete=False) as temp_output:
            output_path = temp_output.name

        try:
            sf.write(output_path, wav, sample_rate)
            content = Path(output_path).read_bytes()
        finally:
            if Path(output_path).exists():
                os.unlink(output_path)
            if cleanup_path and Path(cleanup_path).exists():
                os.unlink(cleanup_path)

        headers = {
            "X-Language": language,
            "X-Sample-Rate": str(sample_rate),
            "X-Audio-Duration": f"{len(wav) / float(sample_rate):.3f}",
        }
        if options["seed"] is not None:
            headers["X-Seed"] = str(options["seed"])
        if warnings:
            headers["X-Warning"] = "; ".join(warnings)
        return {"content": content, "content_type": "audio/wav", "headers": headers}
