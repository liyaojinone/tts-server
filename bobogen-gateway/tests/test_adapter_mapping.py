import asyncio
from types import SimpleNamespace

import pytest

from app.schemas.synthesize import OutputOptions, SynthesizeParameters, UnifiedSynthesizeRequest


def test_qwen3_adapter_routes_tasks_to_matching_service_endpoints():
    from app.adapters.qwen3_asr import Qwen3ASRAdapter

    adapter = Qwen3ASRAdapter()

    assert adapter.path_for_generate_task("asr.transcribe") == "/v1/transcribe"
    assert adapter.path_for_generate_task("audio.align") == "/v1/align"


def test_qwen3_adapter_preserves_provider_error_message_and_status(monkeypatch):
    import app.adapters.qwen3_asr as qwen3_asr
    from app.core.exceptions import GatewayError
    from app.schemas.generate import GenerateRequest

    class FakeResponse:
        status_code = 400
        is_error = True

        def raise_for_status(self):
            raise qwen3_asr.httpx.HTTPStatusError(
                "400 Bad Request",
                request=qwen3_asr.httpx.Request("POST", "http://127.0.0.1:5112/v1/align"),
                response=qwen3_asr.httpx.Response(400),
            )

        def json(self):
            return {
                "error": {
                    "code": "UNSUPPORTED_TASK",
                    "message": "Unsupported language: 'auto'.",
                    "details": {},
                }
            }

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(qwen3_asr.httpx, "AsyncClient", FakeAsyncClient)
    adapter = qwen3_asr.Qwen3ASRAdapter()
    provider = SimpleNamespace(
        runtime=SimpleNamespace(request_timeout_ms=1000),
        network=SimpleNamespace(base_url="http://127.0.0.1:5112"),
    )
    request = GenerateRequest(
        model="qwen3_forced_aligner_0_6b",
        task="audio.align",
        input={"audio": "E:/audio.wav", "text": "你好", "language": "auto"},
        parameters={"granularity": "word"},
        output={"format": "json"},
    )

    with pytest.raises(GatewayError) as exc:
        asyncio.run(adapter.generate(provider, request))

    assert exc.value.message == "Unsupported language: 'auto'."
    assert exc.value.status_code == 400
    assert exc.value.details["provider_error_code"] == "UNSUPPORTED_TASK"


def test_base_adapter_wraps_upstream_error_status_with_body(monkeypatch):
    import app.adapters.base as base_module
    from app.adapters.indextts import IndexTTSAdapter
    from app.core.exceptions import ProviderRequestError

    class FakeResponse:
        status_code = 400

        # 上游真实返回体：index-tts-service 只接受 wav
        text = "Internal Server Error"

        content = b""
        headers = {"content-type": "text/plain"}

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def request(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(base_module.httpx, "AsyncClient", FakeAsyncClient)
    adapter = IndexTTSAdapter()
    provider = SimpleNamespace(
        provider_id="index_tts_2",
        runtime=SimpleNamespace(request_timeout_ms=1000),
        network=SimpleNamespace(base_url="http://127.0.0.1:5104"),
    )
    request = UnifiedSynthesizeRequest(
        text="你好",
        voice_id="index-default",
        language="zh",
        parameters=SynthesizeParameters(),
        output=OutputOptions(format="mp3", sample_rate=24000),
    )

    with pytest.raises(ProviderRequestError) as exc:
        asyncio.run(adapter.synthesize(provider, request))

    assert exc.value.code == "PROVIDER_REQUEST_FAILED"
    assert exc.value.status_code == 400
    assert exc.value.details["upstream_status"] == 400
    assert exc.value.details["upstream_body"] == "Internal Server Error"
    assert exc.value.details["provider_id"] == "index_tts_2"


def _diarization_provider():
    from types import SimpleNamespace

    return SimpleNamespace(
        provider_id="campplus_speaker_diarization",
        runtime=SimpleNamespace(request_timeout_ms=1000),
        network=SimpleNamespace(base_url="http://127.0.0.1:5113"),
    )


def _diarization_request():
    from app.schemas.generate import GenerateRequest

    return GenerateRequest(
        model="campplus_speaker_diarization",
        task="audio.diarize",
        input={"audio": "E:/audio/too-short.wav"},
        output={"format": "json"},
    )


def test_speaker_diarization_adapter_preserves_provider_error_detail(monkeypatch):
    """R-35：provider 的 400 业务原因必须透传到网关，不能变成 500。"""

    import app.adapters.speaker_diarization as diarization_module
    from app.core.exceptions import ProviderRequestError

    reason = "音频过短：说话人分离至少需要约 5 秒有效音频，请更换更长的片段后重试。"

    class FakeResponse:
        status_code = 400
        text = '{"error": {"code": "INVALID_AUDIO", "message": "%s", "details": {}}}' % reason

        def json(self):
            return {"error": {"code": "INVALID_AUDIO", "message": reason, "details": {}}}

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(diarization_module.httpx, "AsyncClient", FakeAsyncClient)
    adapter = diarization_module.SpeakerDiarizationAdapter()

    with pytest.raises(ProviderRequestError) as exc:
        asyncio.run(adapter.generate(_diarization_provider(), _diarization_request()))

    assert exc.value.code == "PROVIDER_REQUEST_FAILED"
    assert exc.value.status_code == 400
    assert reason in exc.value.message
    assert exc.value.details["upstream_status"] == 400
    assert exc.value.details["upstream_path"] == "/v1/diarize"
    assert exc.value.details["provider_error_code"] == "INVALID_AUDIO"
    assert exc.value.details["provider_id"] == "campplus_speaker_diarization"


def test_speaker_diarization_adapter_maps_provider_500_to_bad_gateway(monkeypatch):
    """R-35：provider 5xx 时带上响应体文本，映射为 502 而不是裸 500。"""

    import app.adapters.speaker_diarization as diarization_module
    from app.core.exceptions import ProviderRequestError

    class FakeResponse:
        status_code = 500
        text = "RuntimeError: CUDA out of memory"

        def json(self):
            raise ValueError("not json")

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(diarization_module.httpx, "AsyncClient", FakeAsyncClient)
    adapter = diarization_module.SpeakerDiarizationAdapter()

    with pytest.raises(ProviderRequestError) as exc:
        asyncio.run(adapter.generate(_diarization_provider(), _diarization_request()))

    assert exc.value.status_code == 502
    assert "CUDA out of memory" in exc.value.message
    assert exc.value.details["upstream_status"] == 500
    assert exc.value.details["upstream_body"] == "RuntimeError: CUDA out of memory"


def test_speaker_diarization_adapter_reads_fastapi_detail_field(monkeypatch):
    import app.adapters.speaker_diarization as diarization_module
    from app.core.exceptions import ProviderRequestError

    class FakeResponse:
        status_code = 422
        text = '{"detail": "input.audio is required"}'

        def json(self):
            return {"detail": "input.audio is required"}

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(diarization_module.httpx, "AsyncClient", FakeAsyncClient)
    adapter = diarization_module.SpeakerDiarizationAdapter()

    with pytest.raises(ProviderRequestError) as exc:
        asyncio.run(adapter.generate(_diarization_provider(), _diarization_request()))

    assert exc.value.status_code == 422
    assert "input.audio is required" in exc.value.message


def test_speaker_diarization_adapter_routes_task_to_diarize_endpoint():
    from app.adapters.speaker_diarization import SpeakerDiarizationAdapter

    adapter = SpeakerDiarizationAdapter()

    assert adapter.path_for_generate_task("audio.diarize") == "/v1/diarize"


def test_cosyvoice_mapping_uses_unified_synthesize_endpoint():
    from app.adapters.cosyvoice import CosyVoiceAdapter

    adapter = CosyVoiceAdapter()
    request = UnifiedSynthesizeRequest(
        text="你好",
        voice_id="中文女",
        language="zh",
        parameters=SynthesizeParameters(
            speed=1.2,
            instruction="温柔一点",
            reference_audio="E:/AiModel/tts/ref.wav",
            reference_text="你好",
        ),
        output=OutputOptions(format="wav", sample_rate=24000),
    )

    mapped = adapter.build_request(request)

    assert mapped.path == "/v1/synthesize"
    assert mapped.json["text"] == "你好"
    assert mapped.json["voice_id"] == "中文女"
    assert mapped.json["language"] == "zh"
    assert mapped.json["parameters"]["speed"] == 1.2
    assert mapped.json["parameters"]["instruction"] == "温柔一点"
    assert mapped.json["parameters"]["reference_audio"] == "E:/AiModel/tts/ref.wav"
    assert mapped.json["parameters"]["reference_text"] == "你好"
    assert mapped.json["output"]["format"] == "wav"
    assert mapped.json["output"]["sample_rate"] == 24000


def test_f5tts_mapping_uses_unified_synthesize_endpoint():
    from app.adapters.f5tts import F5TTSAdapter

    adapter = F5TTSAdapter()
    request = UnifiedSynthesizeRequest(
        text="你好",
        voice_id="f5-default",
        language="zh",
        parameters=SynthesizeParameters(
            speed=1.0,
            reference_audio="E:/AiModel/tts/ref.wav",
            reference_text="你好",
            extra={"nfe_step": 16},
        ),
        output=OutputOptions(format="wav", sample_rate=24000),
    )

    mapped = adapter.build_request(request)

    assert mapped.path == "/v1/synthesize"
    assert mapped.json["text"] == "你好"
    assert mapped.json["voice_id"] == "f5-default"
    assert mapped.json["language"] == "zh"
    assert mapped.json["parameters"]["reference_audio"] == "E:/AiModel/tts/ref.wav"
    assert mapped.json["parameters"]["reference_text"] == "你好"
    assert mapped.json["parameters"]["extra"]["nfe_step"] == 16
    assert mapped.json["output"]["format"] == "wav"
    assert mapped.json["output"]["sample_rate"] == 24000


def test_gptsovits_mapping_uses_unified_synthesize_endpoint():
    from app.adapters.gptsovits import GPTSoVITSAdapter

    adapter = GPTSoVITSAdapter()
    request = UnifiedSynthesizeRequest(
        text="你好",
        voice_id="nahida",
        language="zh",
        parameters=SynthesizeParameters(
            speed=1.1,
            reference_audio="E:/AiModel/tts/ref.wav",
            reference_text="我是参考文本",
        ),
        output=OutputOptions(format="wav", sample_rate=32000),
    )

    mapped = adapter.build_request(request)

    assert mapped.path == "/v1/synthesize"
    assert mapped.json["text"] == "你好"
    assert mapped.json["voice_id"] == "nahida"
    assert mapped.json["language"] == "zh"
    assert mapped.json["parameters"]["reference_audio"] == "E:/AiModel/tts/ref.wav"
    assert mapped.json["parameters"]["reference_text"] == "我是参考文本"
    assert mapped.json["parameters"]["speed"] == 1.1
    assert mapped.json["output"]["format"] == "wav"
    assert mapped.json["output"]["sample_rate"] == 32000
    assert "ref_audio_path" not in mapped.json


def test_indextts_mapping_keeps_emotion_reference_audio_inside_extra():
    from app.adapters.indextts import IndexTTSAdapter

    adapter = IndexTTSAdapter()
    request = UnifiedSynthesizeRequest(
        text="你好",
        voice_id="index-default",
        language="zh",
        parameters=SynthesizeParameters(
            reference_audio="E:/AiModel/tts/speaker.wav",
            reference_text="主参考文本",
            extra={"emotion_reference_audio": "E:/AiModel/tts/emotion.wav"},
        ),
        output=OutputOptions(format="wav", sample_rate=22050),
    )

    mapped = adapter.build_request(request)

    assert mapped.path == "/v1/synthesize"
    assert mapped.json["parameters"]["reference_audio"] == "E:/AiModel/tts/speaker.wav"
    assert mapped.json["parameters"]["reference_text"] == "主参考文本"
    assert mapped.json["parameters"]["extra"]["emotion_reference_audio"] == "E:/AiModel/tts/emotion.wav"
    assert "emotion_reference_audio" not in mapped.json["parameters"]


def test_voxcpm_mapping_keeps_instruction_and_reference_fields():
    from app.adapters.voxcpm import VoxCPMAdapter

    adapter = VoxCPMAdapter()
    request = UnifiedSynthesizeRequest(
        text="你好",
        voice_id="voxcpm2-default",
        language="zh",
        parameters=SynthesizeParameters(
            instruction="成熟男声，稳重",
            reference_audio="E:/AiModel/tts/ref.wav",
            reference_text="这是参考文本",
            extra={"cfg_value": 2.5, "inference_timesteps": 12},
        ),
        output=OutputOptions(format="wav", sample_rate=48000),
    )

    mapped = adapter.build_request(request)

    assert mapped.path == "/v1/synthesize"
    assert mapped.json["parameters"]["instruction"] == "成熟男声，稳重"
    assert mapped.json["parameters"]["reference_audio"] == "E:/AiModel/tts/ref.wav"
    assert mapped.json["parameters"]["reference_text"] == "这是参考文本"
    assert mapped.json["parameters"]["extra"]["cfg_value"] == 2.5
    assert mapped.json["parameters"]["extra"]["inference_timesteps"] == 12


def test_generate_tts_mapping_preserves_extra_model_parameters():
    from app.adapters.indextts import IndexTTSAdapter
    from app.schemas.generate import GenerateRequest

    adapter = IndexTTSAdapter()
    generate_request = GenerateRequest(
        model="index_tts_2",
        task="tts.speech",
        input={"text": "你好", "voice": "index-default", "language": "zh"},
        parameters={
            "reference_audio": "E:/AiModel/tts/speaker.wav",
            "reference_text": "主参考文本",
            "emotion_reference_audio": "E:/AiModel/tts/emotion.wav",
            "emo_alpha": 1.2,
            "extra": {"temperature": 0.8},
        },
        output={"format": "wav", "sample_rate": 22050},
    )

    synthesize_request = adapter.build_synthesize_request_from_generate(generate_request)
    mapped = adapter.build_request(synthesize_request)

    assert mapped.json["text"] == "你好"
    assert mapped.json["voice_id"] == "index-default"
    assert mapped.json["parameters"]["reference_audio"] == "E:/AiModel/tts/speaker.wav"
    assert mapped.json["parameters"]["reference_text"] == "主参考文本"
    assert mapped.json["parameters"]["extra"]["emotion_reference_audio"] == "E:/AiModel/tts/emotion.wav"
    assert mapped.json["parameters"]["extra"]["emo_alpha"] == 1.2
    assert mapped.json["parameters"]["extra"]["temperature"] == 0.8
