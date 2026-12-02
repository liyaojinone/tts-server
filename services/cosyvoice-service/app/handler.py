from pathlib import Path
import os
import sys
import tempfile

from bobogen_protocol.models import CloneResponse, CloneStatusResponse, HealthResponse, Voice, VoicesResponse
from bobogen_service_kit.profiles import ProfileStore


ROOT_DIR = Path(__file__).resolve().parents[3]
COSYVOICE_ROOT = Path(os.environ.get("COSYVOICE_REPO_DIR", ROOT_DIR / "models" / "cosyvoice" / "repo"))

THIRD_PARTY_DIR = str(COSYVOICE_ROOT / "third_party" / "Matcha-TTS")
if THIRD_PARTY_DIR not in sys.path:
    sys.path.insert(0, THIRD_PARTY_DIR)
if str(COSYVOICE_ROOT) not in sys.path:
    sys.path.insert(0, str(COSYVOICE_ROOT))


class CosyVoiceHandler:
    def __init__(self, test_mode: bool = False):
        self.test_mode = test_mode
        self.sft_model = None
        self.zero_shot_model = None
        self.last_error = None
        profile_dir = os.environ.get("COSYVOICE_PROFILE_DIR")
        self.profile_store = ProfileStore(
            Path(profile_dir) if profile_dir else ROOT_DIR / "services" / "cosyvoice-service" / "data" / "profiles"
        )

    def _load_zero_shot_model(self):
        if self.zero_shot_model is None:
            from cosyvoice.cli.cosyvoice import CosyVoice2

            self.zero_shot_model = CosyVoice2(
                model_dir=str(COSYVOICE_ROOT / "pretrained_models" / "CosyVoice2-0.5B"),
                load_jit=False,
                load_trt=False,
                fp16=True,
            )
        return self.zero_shot_model

    async def warmup(self):
        if self.test_mode:
            return {"status": "ok", "mode": "test"}
        try:
            self._load_zero_shot_model()
            self.last_error = None
        except Exception as exc:
            self.last_error = str(exc)
            raise
        return {"status": "ready", "model": "CosyVoice2", "mode": "zero_shot"}

    async def health(self):
        payload = HealthResponse(status="ok", model="CosyVoice", version="local").model_dump()
        # ready 表示 zero_shot 权重是否已加载；懒加载模式下进程存活但未加载权重时不可直接合成。
        payload["ready"] = self.zero_shot_model is not None or self.test_mode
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
                "mode": "zero_shot",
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
        # CosyVoice 只开 zero_shot，没有内置说话人；占位音色 "clone" 已下线。
        voices: list[Voice] = []
        for profile in self.profile_store.list():
            if language and profile.get("language") and profile["language"] != language:
                continue
            voices.append(
                Voice(
                    voice_id=profile["voice_id"],
                    name=profile.get("name") or profile["voice_id"],
                    language=[profile.get("language") or "zh"],
                    description="CosyVoice cloned voice profile backed by reference audio",
                    tags=["clone", "reference"],
                    metadata={
                        "mode": "zero_shot",
                        "reference_audio": profile.get("reference_audio"),
                        "reference_text": profile.get("reference_text"),
                        "emotion": profile.get("emotion"),
                    },
                )
            )
        return VoicesResponse(voices=voices, total=len(voices), page=page, page_size=page_size).model_dump()

    async def synthesize(self, request, reference_audio=None, reference_text=None):
        if self.test_mode:
            return {"content": b"RIFF", "content_type": "audio/wav", "headers": {"X-Audio-Duration": "1.0"}}

        text = request.text
        speed = request.parameters.speed
        profile = None
        has_reference_audio = request.parameters.reference_audio or reference_audio is not None
        if request.voice_id != "clone" and not has_reference_audio:
            profile = self.profile_store.load(request.voice_id)
        profile_reference_audio = (profile or {}).get("reference_audio")
        if request.voice_id != "clone" and not profile and not has_reference_audio:
            raise ValueError("CosyVoice2 requires reference audio for zero-shot synthesis")
        if reference_audio is None and not request.parameters.reference_audio and not profile_reference_audio:
            raise ValueError("CosyVoice2 clone mode requires reference audio")

        if reference_audio is not None:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_ref:
                temp_ref.write(await reference_audio.read())
                reference_audio_path = temp_ref.name
        else:
            reference_audio_path = request.parameters.reference_audio or profile_reference_audio

        model = self._load_zero_shot_model()
        prompt_text = reference_text or request.parameters.reference_text or (profile or {}).get("reference_text") or ""
        audio_chunks = []
        for item in model.inference_zero_shot(text, prompt_text, str(reference_audio_path), stream=False, speed=speed):
            audio_chunks.append(item["tts_speech"])

        import torch
        import torchaudio

        output = torch.concat(audio_chunks, dim=1)
        sample_rate = 22050
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_output:
            output_path = temp_output.name
        torchaudio.save(output_path, output, sample_rate, format="wav")
        content = Path(output_path).read_bytes()
        os.unlink(output_path)
        duration_seconds = output.shape[1] / float(sample_rate)
        return {
            "content": content,
            "content_type": "audio/wav",
            "headers": {
                "X-Sample-Rate": str(sample_rate),
                "X-Audio-Duration": f"{duration_seconds:.3f}",
            },
        }
