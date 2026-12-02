from fastapi.testclient import TestClient


def test_models_endpoint_lists_tts_models_from_existing_providers():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models")

    assert response.status_code == 200
    models = response.json()["models"]
    f5 = next(model for model in models if model["id"] == "gpt_sovits_v2pro")
    assert f5["provider_id"] == "gpt_sovits_v2pro"
    assert f5["tasks"] == ["tts.speech"]
    assert "audio/wav" in f5["outputs"]
    assert f5["enabled"] is True

    stable_audio = next(model for model in models if model["id"] == "stable_audio_3_small_sfx")
    assert stable_audio["provider_id"] == "stable_audio_3_small_sfx"
    assert stable_audio["tasks"] == ["audio.generate"]
    assert "audio/wav" in stable_audio["outputs"]

    stable_audio_music = next(model for model in models if model["id"] == "stable_audio_3_small_music")
    assert stable_audio_music["provider_id"] == "stable_audio_3_small_music"
    assert stable_audio_music["tasks"] == ["audio.generate"]
    assert "audio/wav" in stable_audio_music["outputs"]


def test_model_detail_does_not_declare_placeholder_voices():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/gpt_sovits_v2pro")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "gpt_sovits_v2pro"
    assert payload["tasks"] == ["tts.speech"]
    # 零样本克隆模型没有内置说话人：音色必须来自 /v1/clone，不能声明占位音色。
    assert payload["voices"] == []
    assert payload["capabilities"]["reference_audio"] is True


def test_zero_shot_tts_models_declare_no_placeholder_voices():
    """
    这五个模型推理时必须有参考音频，早期硬编码的 "默认音色" 只是模型信息卡，
    选中后合成必然报 requires reference audio。守卫这里防止再被加回来。
    """
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    retired_ids = {"index-default", "f5-default", "default", "clone", "voxcpm2-default"}
    for model_id in ("index_tts_2", "cosyvoice2", "gpt_sovits_v2pro", "voxcpm2"):
        response = client.get(f"/v1/models/{model_id}")
        assert response.status_code == 200, model_id
        payload = response.json()
        declared = {voice["voice_id"] for voice in payload["voices"]}
        assert declared == set(), f"{model_id} 不应声明任何内置音色，实际 {declared}"
        assert not (declared & retired_ids), model_id


def test_indextts_model_declares_emotion_capabilities():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/index_tts_2")

    assert response.status_code == 200
    capabilities = response.json()["capabilities"]
    # 文本情感：服务层已把 instruction 翻译成 use_emo_text
    assert capabilities["instruction"] is True

    # 数值情感：service 层 emotion.py 把标签翻成 8 维向量，客户端走 parameter 通道
    emotion = capabilities["emotion"]
    assert emotion["enabled"] is True
    assert emotion["mode"] == "selection"
    assert emotion["intensityControl"] is True
    assert emotion["implementations"] == [
        "parameter",
        "emotion_vector",
        "reference_audio",
        "voice_emotion_split",
    ]
    assert emotion["availableEmotions"] == [
        "happy",
        "angry",
        "sad",
        "fearful",
        "disgusted",
        "melancholic",
        "surprised",
        "neutral",
    ]
    assert emotion["vector"]["dimension"] == 8
    assert emotion["vector"]["maxSum"] == 0.8
    # 强度默认值按实现分档：标签/向量档保持 1.0，参考音频档对齐官方 0.65
    assert emotion["intensity"]["defaults"] == {
        "parameter": 1.0,
        "emotion_vector": 1.0,
        "reference_audio": 0.65,
        "voice_emotion_split": 0.65,
        "instruction": 1.0,
    }

    # 读音表：服务层按请求临时注入 term_glossary，客户端只下发命中的词条
    assert capabilities["pronunciationDict"] is True
    assert capabilities["pronunciation"]["delivery"] == "request-glossary"
    assert capabilities["pronunciation"]["alphabets"] == ["pinyin"]
    assert capabilities["pronunciation"]["format"] == "pinyin-tone-digit"
    assert capabilities["pronunciation"]["case"] == "upper"


def test_tts_models_declare_only_reachable_controls():
    """每条滑杆必须在服务端 handler 里真的有人读，否则界面不该画出来。"""
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    def controls_of(model_id: str) -> dict:
        response = client.get(f"/v1/models/{model_id}")
        assert response.status_code == 200
        return response.json()["capabilities"]["controls"]

    # IndexTTS 的语速/音高/音量靠 index-tts-service 的成品后处理，三项都真实可调
    index_tts_controls = controls_of("index_tts_2")
    assert index_tts_controls["speed"]["supported"] is True
    assert index_tts_controls["speed"]["min"] == 0.5
    assert index_tts_controls["speed"]["max"] == 2.0
    assert index_tts_controls["pitch"]["supported"] is True
    assert index_tts_controls["volume"]["supported"] is True

    # CosyVoice2 / F5-TTS / GPT-SoVITS 只把 speed 传进推理，pitch/volume 没人读
    for model_id in ("cosyvoice2", "gpt_sovits_v2pro"):
        controls = controls_of(model_id)
        assert controls["speed"]["supported"] is True
        assert controls["pitch"] == {"supported": False}
        assert controls["volume"] == {"supported": False}

    # VoxCPM2 的 generate() 不接受任何速度类参数
    voxcpm_controls = controls_of("voxcpm2")
    assert voxcpm_controls["speed"] == {"supported": False}
    assert voxcpm_controls["pitch"] == {"supported": False}
    assert voxcpm_controls["volume"] == {"supported": False}


def test_tts_instruction_declared_only_where_handler_reads_it():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    assert client.get("/v1/models/index_tts_2").json()["capabilities"]["instruction"] is True
    assert client.get("/v1/models/voxcpm2").json()["capabilities"]["instruction"] is True
    # CosyVoice / F5 / GPT-SoVITS 的 handler 不读 instruction，声明了就是假入口
    for model_id in ("cosyvoice2", "gpt_sovits_v2pro"):
        response = client.get(f"/v1/models/{model_id}")
        assert response.json()["capabilities"]["instruction"] is False


def test_voxcpm_model_declares_freeform_instruction_languages_and_ultimate_cloning():
    """VoxCPM2 的 instruction 是自由文本风格前缀，语言/采样率必须按引擎真实能力声明。"""
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/voxcpm2")

    assert response.status_code == 200
    capabilities = response.json()["capabilities"]

    # 服务层把描述去掉括号后拼成 "(描述)文本"，不是标签选择
    assert capabilities["instructionMode"] == "freeform"
    assert len(capabilities["instructionExamples"]) >= 3
    # 引擎支持 30 语种 + 9 种中文方言，这里只下发客户端 LanguageType 认识的交集
    assert {"zh", "en", "ko", "yue"}.issubset(set(capabilities["languages"]))
    # VoxCPM2 原生 48kHz，客户端不该再按 32kHz 兜底重采样
    assert capabilities["sampleRate"] == 48000
    # 对应 parameters.extra.use_prompt_as_reference（参考音频 + 转写文本）
    assert capabilities["ultimateCloning"] is True
    # 引擎没有情感参数，风格只走 instruction，不能长出假的情感选择器
    assert "emotion" not in capabilities

    # 这些是 VoxCPM2 专属字段，别的 TTS 模型不该跟着声明
    index_tts_capabilities = client.get("/v1/models/index_tts_2").json()["capabilities"]
    for key in (
        "instructionMode",
        "instructionExamples",
        "languages",
        "sampleRate",
        "ultimateCloning",
    ):
        assert key not in index_tts_capabilities, key


def test_stable_audio3_model_detail_describes_audio_generation():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/stable_audio_3_small_sfx")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "stable_audio_3_small_sfx"
    assert payload["provider_id"] == "stable_audio_3_small_sfx"
    assert payload["tasks"] == ["audio.generate"]
    assert payload["voices"] == []
    assert payload["input_schema"]["properties"]["prompt"]["type"] == "string"
    assert "prompt" in payload["input_schema"]["required"]
    assert "duration" in payload["parameters_schema"]["properties"]
    assert payload["parameters_schema"]["properties"]["batch_size"]["default"] == 1
    assert payload["examples"][0]["request"]["model"] == "stable_audio_3_small_sfx"
    assert payload["examples"][0]["request"]["parameters"]["cfg_scale"] == 1.0


def test_stable_audio3_medium_model_detail_reuses_audio_generation_schema():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/stable_audio_3_medium")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "stable_audio_3_medium"
    assert payload["provider_id"] == "stable_audio_3_medium"
    assert payload["tasks"] == ["audio.generate"]
    assert payload["input_schema"]["properties"]["prompt"]["type"] == "string"
    assert "duration" in payload["parameters_schema"]["properties"]
    assert payload["examples"][0]["request"]["model"] == "stable_audio_3_medium"


def test_stable_audio3_small_music_model_detail_reuses_audio_generation_schema():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/stable_audio_3_small_music")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "stable_audio_3_small_music"
    assert payload["provider_id"] == "stable_audio_3_small_music"
    assert payload["tasks"] == ["audio.generate"]
    assert payload["input_schema"]["properties"]["prompt"]["type"] == "string"
    assert "duration" in payload["parameters_schema"]["properties"]
    assert payload["examples"][0]["request"]["model"] == "stable_audio_3_small_music"


def test_qwen3_asr_model_detail_describes_transcription_schema():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/qwen3_asr_0_6b")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "qwen3_asr_0_6b"
    assert payload["provider_id"] == "qwen3_asr_0_6b"
    assert payload["tasks"] == ["asr.transcribe"]
    assert payload["outputs"] == ["application/json"]
    assert "audio" in payload["input_schema"]["properties"]
    assert "audio" in payload["input_schema"]["required"]
    assert payload["input_schema"]["properties"]["language"]["default"] == "auto"
    assert payload["parameters_schema"]["properties"]["timestamps"]["default"] is False
    assert payload["parameters_schema"]["properties"]["batch_size"]["default"] == 2
    audio_schema = payload["input_schema"]["properties"]["audio"]
    assert any(option.get("type") == "array" for option in audio_schema["anyOf"])
    assert payload["output_schema"]["properties"]["format"]["default"] == "json"
    assert payload["examples"][0]["request"]["model"] == "qwen3_asr_0_6b"
    assert payload["examples"][0]["request"]["task"] == "asr.transcribe"
    assert payload["examples"][0]["request"]["parameters"]["batch_size"] == 2


def test_qwen3_forced_aligner_model_detail_describes_alignment_schema():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/qwen3_forced_aligner_0_6b")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "qwen3_forced_aligner_0_6b"
    assert payload["provider_id"] == "qwen3_forced_aligner_0_6b"
    assert payload["tasks"] == ["audio.align"]
    assert payload["outputs"] == ["application/json"]
    assert set(payload["input_schema"]["required"]) == {"audio", "text", "language"}
    assert "clip_start" in payload["input_schema"]["properties"]
    assert payload["parameters_schema"]["properties"]["granularity"]["default"] == "word"
    assert payload["output_schema"]["properties"]["format"]["default"] == "json"
    assert payload["examples"][0]["request"]["model"] == "qwen3_forced_aligner_0_6b"
    assert payload["examples"][0]["request"]["task"] == "audio.align"


def test_campplus_speaker_diarization_model_detail_describes_diarization_schema():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/campplus_speaker_diarization")

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "campplus_speaker_diarization"
    assert payload["provider_id"] == "campplus_speaker_diarization"
    assert payload["tasks"] == ["audio.diarize"]
    assert payload["outputs"] == ["application/json"]
    assert payload["input_schema"]["required"] == ["audio"]
    assert "clip_start" in payload["input_schema"]["properties"]
    assert payload["parameters_schema"]["properties"]["oracle_num"]["default"] is None
    assert payload["parameters_schema"]["properties"]["min_duration"]["default"] == 0.0
    assert payload["output_schema"]["properties"]["format"]["default"] == "json"
    assert payload["examples"][0]["request"]["model"] == "campplus_speaker_diarization"
    assert payload["examples"][0]["request"]["task"] == "audio.diarize"


def test_tts_model_detail_describes_dynamic_parameters():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.get("/v1/models/gpt_sovits_v2pro")

    assert response.status_code == 200
    payload = response.json()
    assert payload["input_schema"]["properties"]["text"]["type"] == "string"
    assert "text" in payload["input_schema"]["required"]
    assert "reference_audio" in payload["parameters_schema"]["properties"]
    assert "speed" in payload["parameters_schema"]["properties"]
    assert payload["examples"][0]["request"]["task"] == "tts.speech"
    assert payload["examples"][0]["request"]["parameters"]["reference_audio"]["kind"] == "path"


def test_generate_tts_speech_json_calls_adapter_generate():
    from app.main import create_app
    from app.services.audio_service import AudioResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    calls = {"started": [], "generated": []}

    async def fake_ensure_started(provider_id):
        calls["started"].append(provider_id)
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            calls["generated"].append((provider.provider_id, request.task, request.input["text"]))
            return AudioResult(
                content=b"RIFF",
                content_type="audio/wav",
                duration_seconds=2.5,
                sample_rate=24000,
                format="wav",
            )

    manager.ensure_started = fake_ensure_started
    registry._adapters["gpt_sovits_v2pro"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "gpt_sovits_v2pro",
            "task": "tts.speech",
            "input": {"text": "你好", "voice": "f5-default", "language": "zh"},
            "parameters": {"reference_audio": {"kind": "path", "path": "E:/AiModel/tts/ref.wav"}},
            "output": {"format": "wav", "sample_rate": 24000},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/wav")
    assert response.headers["x-provider-id"] == "gpt_sovits_v2pro"
    assert response.headers["x-model-id"] == "gpt_sovits_v2pro"
    assert response.headers["x-task"] == "tts.speech"
    assert calls["started"] == ["gpt_sovits_v2pro"]
    assert calls["generated"] == [("gpt_sovits_v2pro", "tts.speech", "你好")]


def test_generate_can_return_json_result_from_adapter():
    from app.main import create_app
    from app.services.generate_result import JsonResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            return JsonResult(
                payload={
                    "text": "你好，世界。",
                    "language": "zh",
                    "duration_seconds": 1.25,
                    "segments": [],
                }
            )

    manager.ensure_started = fake_ensure_started
    registry._adapters["gpt_sovits_v2pro"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "gpt_sovits_v2pro",
            "task": "tts.speech",
            "input": {"text": "ignored", "voice": "f5-default", "language": "zh"},
            "parameters": {},
            "output": {"format": "json"},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-provider-id"] == "gpt_sovits_v2pro"
    assert response.json()["text"] == "你好，世界。"


def test_generate_stable_audio3_validates_registered_parameters_and_calls_adapter_generate():
    from app.main import create_app
    from app.services.audio_service import AudioResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    calls = {"started": [], "generated": []}

    async def fake_ensure_started(provider_id):
        calls["started"].append(provider_id)
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            calls["generated"].append(
                (
                    provider.provider_id,
                    request.input["prompt"],
                    request.parameters["duration"],
                    request.parameters["batch_size"],
                )
            )
            return AudioResult(
                content=b"RIFF",
                content_type="audio/wav",
                duration_seconds=request.parameters["duration"],
                sample_rate=44100,
                format="wav",
            )

    manager.ensure_started = fake_ensure_started
    registry._adapters["stable_audio_3_small_sfx"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_small_sfx",
            "task": "audio.generate",
            "input": {"prompt": "short cinematic whoosh impact"},
            "parameters": {
                "duration": 5,
                "steps": 8,
                "cfg_scale": 1.0,
                "seed": 1234,
                "batch_size": 1,
                "truncate_output_to_duration": True,
            },
            "output": {"format": "wav", "sample_rate": 44100},
        },
    )

    assert response.status_code == 200
    assert response.headers["x-provider-id"] == "stable_audio_3_small_sfx"
    assert calls["started"] == ["stable_audio_3_small_sfx"]
    assert calls["generated"] == [("stable_audio_3_small_sfx", "short cinematic whoosh impact", 5, 1)]


def test_generate_stable_audio3_missing_prompt_returns_invalid_request():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_small_sfx",
            "task": "audio.generate",
            "input": {},
            "parameters": {"duration": 5},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == "INVALID_REQUEST"
    assert "input.prompt" in payload["error"]["message"]


def test_generate_multipart_upload_resolves_file_inputs_to_temp_paths():
    from pathlib import Path

    from app.main import create_app
    from app.services.audio_service import AudioResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    seen = {}

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            path = request.parameters["reference_audio"]
            seen["path"] = path
            seen["exists_during_generate"] = Path(path).exists()
            seen["content"] = Path(path).read_bytes()
            return AudioResult(content=b"RIFF", content_type="audio/wav")

    manager.ensure_started = fake_ensure_started
    registry._adapters["gpt_sovits_v2pro"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        data={
            "request": """{
                "model": "gpt_sovits_v2pro",
                "task": "tts.speech",
                "input": {"text": "你好", "voice": "f5-default"},
                "parameters": {"reference_audio": {"kind": "upload", "field": "ref_audio"}},
                "output": {"format": "wav"}
            }"""
        },
        files={"ref_audio": ("speaker.wav", b"RIFFspeaker", "audio/wav")},
    )

    assert response.status_code == 200
    assert seen["exists_during_generate"] is True
    assert seen["content"] == b"RIFFspeaker"
    assert not Path(seen["path"]).exists()


def test_generate_asr_multipart_upload_resolves_input_audio_to_temp_path():
    from pathlib import Path

    from app.main import create_app
    from app.services.generate_result import JsonResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    seen = {}

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            path = request.input["audio"]
            seen["provider_id"] = provider.provider_id
            seen["path"] = path
            seen["exists_during_generate"] = Path(path).exists()
            seen["content"] = Path(path).read_bytes()
            return JsonResult(payload={"text": "hello", "language": "en", "segments": []})

    manager.ensure_started = fake_ensure_started
    registry._adapters["qwen3_asr_0_6b"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        data={
            "request": """{
                "model": "qwen3_asr_0_6b",
                "task": "asr.transcribe",
                "input": {"audio": {"kind": "upload", "field": "audio"}, "language": "auto"},
                "parameters": {"mode": "offline", "timestamps": false},
                "output": {"format": "json"}
            }"""
        },
        files={"audio": ("speech.wav", b"RIFFspeech", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-provider-id"] == "qwen3_asr_0_6b"
    assert response.json()["text"] == "hello"
    assert seen["provider_id"] == "qwen3_asr_0_6b"
    assert seen["exists_during_generate"] is True
    assert seen["content"] == b"RIFFspeech"
    assert not Path(seen["path"]).exists()


def test_generate_audio_align_multipart_upload_resolves_input_audio_to_temp_path():
    from pathlib import Path

    from app.main import create_app
    from app.services.generate_result import JsonResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    seen = {}

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            path = request.input["audio"]
            seen["provider_id"] = provider.provider_id
            seen["task"] = request.task
            seen["path"] = path
            seen["exists_during_generate"] = Path(path).exists()
            seen["content"] = Path(path).read_bytes()
            return JsonResult(
                payload={
                    "text": request.input["text"],
                    "language": request.input["language"],
                    "clip_start": request.input["clip_start"],
                    "segments": [
                        {
                            "text": "你",
                            "start": 0.1,
                            "end": 0.22,
                            "global_start": 120.1,
                            "global_end": 120.22,
                        }
                    ],
                    "model": request.model,
                }
            )

    manager.ensure_started = fake_ensure_started
    registry._adapters["qwen3_forced_aligner_0_6b"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        data={
            "request": """{
                "model": "qwen3_forced_aligner_0_6b",
                "task": "audio.align",
                "input": {
                    "audio": {"kind": "upload", "field": "audio"},
                    "text": "你终于来了。",
                    "language": "Chinese",
                    "clip_start": 120.0
                },
                "parameters": {"granularity": "word"},
                "output": {"format": "json"}
            }"""
        },
        files={"audio": ("line.wav", b"RIFFline", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-provider-id"] == "qwen3_forced_aligner_0_6b"
    assert response.json()["segments"][0]["global_start"] == 120.1
    assert seen["provider_id"] == "qwen3_forced_aligner_0_6b"
    assert seen["task"] == "audio.align"
    assert seen["exists_during_generate"] is True
    assert seen["content"] == b"RIFFline"
    assert not Path(seen["path"]).exists()


def test_generate_audio_diarize_multipart_upload_resolves_input_audio_to_temp_path():
    from pathlib import Path

    from app.main import create_app
    from app.services.generate_result import JsonResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    seen = {}

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            path = request.input["audio"]
            seen["provider_id"] = provider.provider_id
            seen["task"] = request.task
            seen["path"] = path
            seen["exists_during_generate"] = Path(path).exists()
            seen["content"] = Path(path).read_bytes()
            return JsonResult(
                payload={
                    "model": request.model,
                    "clip_start": request.input["clip_start"],
                    "segments": [
                        {
                            "speaker": "SPEAKER_00",
                            "start": 0.1,
                            "end": 1.2,
                            "global_start": 10.1,
                            "global_end": 11.2,
                        }
                    ],
                }
            )

    manager.ensure_started = fake_ensure_started
    registry._adapters["campplus_speaker_diarization"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        data={
            "request": """{
                "model": "campplus_speaker_diarization",
                "task": "audio.diarize",
                "input": {
                    "audio": {"kind": "upload", "field": "audio"},
                    "clip_start": 10.0
                },
                "parameters": {"oracle_num": 2, "min_duration": 0.0},
                "output": {"format": "json"}
            }"""
        },
        files={"audio": ("dialogue.wav", b"RIFFdialogue", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["x-provider-id"] == "campplus_speaker_diarization"
    assert response.json()["segments"][0]["speaker"] == "SPEAKER_00"
    assert seen["provider_id"] == "campplus_speaker_diarization"
    assert seen["task"] == "audio.diarize"
    assert seen["exists_during_generate"] is True
    assert seen["content"] == b"RIFFdialogue"
    assert not Path(seen["path"]).exists()


def test_generate_maps_provider_business_error_to_400_with_reason():
    from app.core.exceptions import ProviderRequestError
    from app.main import create_app

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            # 模拟 CAM++ 服务把短音频业务错误映射成 400 后的 adapter 行为
            raise ProviderRequestError(
                "模型服务请求失败 HTTP 400: 音频过短：说话人分离至少需要约 5 秒有效音频，请更换更长的片段后重试。",
                details={"upstream_status": 400, "upstream_path": "/v1/diarize"},
                status_code=400,
            )

    manager.ensure_started = fake_ensure_started
    registry._adapters["campplus_speaker_diarization"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "campplus_speaker_diarization",
            "task": "audio.diarize",
            "input": {
                "audio": {"kind": "data_uri", "data": "data:audio/wav;base64,UklGRg=="},
            },
            "output": {"format": "json"},
        },
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == "PROVIDER_REQUEST_FAILED"
    assert "音频过短" in payload["error"]["message"]
    assert payload["error"]["details"]["upstream_status"] == 400


def test_generate_json_data_uri_resolves_file_inputs_to_temp_paths():
    from pathlib import Path

    from app.main import create_app
    from app.services.audio_service import AudioResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    seen = {}

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            path = request.parameters["reference_audio"]
            seen["path"] = path
            seen["exists_during_generate"] = Path(path).exists()
            seen["content"] = Path(path).read_bytes()
            return AudioResult(content=b"RIFF", content_type="audio/wav")

    manager.ensure_started = fake_ensure_started
    registry._adapters["gpt_sovits_v2pro"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "gpt_sovits_v2pro",
            "task": "tts.speech",
            "input": {"text": "你好", "voice": "f5-default"},
            "parameters": {"reference_audio": {"kind": "data_uri", "data": "data:audio/wav;base64,UklGRg=="}},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    assert seen["exists_during_generate"] is True
    assert seen["content"] == b"RIFF"
    assert not Path(seen["path"]).exists()


def test_generate_logs_sanitized_request_without_data_uri(caplog):
    import logging

    from app.main import create_app
    from app.services.audio_service import AudioResult

    caplog.set_level(logging.INFO, logger="bobogen_gateway.generate")

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def generate(self, provider, request):
            return AudioResult(content=b"RIFF", content_type="audio/wav")

    manager.ensure_started = fake_ensure_started
    registry._adapters["gpt_sovits_v2pro"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "gpt_sovits_v2pro",
            "task": "tts.speech",
            "input": {"text": "你好", "voice": "f5-default"},
            "parameters": {"reference_audio": {"kind": "data_uri", "data": "data:audio/wav;base64,UklGRg=="}},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 200
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "gpt_sovits_v2pro" in messages
    assert "tts.speech" in messages
    assert "data_uri" in messages
    assert "UklGRg==" not in messages


def test_generate_unknown_model_returns_stable_error_payload():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.post(
        "/v1/generate",
        json={
            "model": "missing-model",
            "task": "tts.speech",
            "input": {"text": "你好", "voice": "default"},
        },
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MODEL_NOT_FOUND"


def test_generate_external_provider_not_started_returns_503_with_start_hint():
    from app.core.exceptions import ProviderExternalStartRequiredError
    from app.main import create_app

    app = create_app()
    manager = app.state.process_manager

    async def fake_ensure_started(provider_id):
        raise ProviderExternalStartRequiredError(
            "Provider stable_audio_3_small_sfx is external. Start it with: bash start.sh --docker --model stable-audio3",
            {"provider_id": provider_id, "compose_service": "stable-audio3"},
        )

    manager.ensure_started = fake_ensure_started

    client = TestClient(app)
    response = client.post(
        "/v1/generate",
        json={
            "model": "stable_audio_3_small_sfx",
            "task": "audio.generate",
            "input": {"prompt": "short cinematic whoosh impact"},
            "parameters": {"duration": 1},
            "output": {"format": "wav"},
        },
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "PROVIDER_EXTERNAL_START_REQUIRED"
    assert "bash start.sh --docker --model stable-audio3" in response.json()["error"]["message"]


def test_generate_unsupported_task_returns_stable_error_payload():
    from app.main import create_app

    app = create_app()
    client = TestClient(app)

    response = client.post(
        "/v1/generate",
        json={
            "model": "gpt_sovits_v2pro",
            "task": "audio.generate",
            "input": {"prompt": "cinematic hit"},
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "UNSUPPORTED_TASK"


def test_legacy_synthesize_endpoint_remains_available():
    from app.main import create_app
    from app.services.audio_service import AudioResult

    app = create_app()
    manager = app.state.process_manager
    registry = app.state.provider_registry

    async def fake_ensure_started(provider_id):
        return manager.get_state(provider_id)

    class StubAdapter:
        provider_type = "stub"

        async def synthesize(self, provider, request, files=None):
            return AudioResult(content=b"RIFF", content_type="audio/wav")

    manager.ensure_started = fake_ensure_started
    registry._adapters["gpt_sovits_v2pro"] = StubAdapter()

    client = TestClient(app)
    response = client.post(
        "/gpt_sovits_v2pro/v1/synthesize",
        json={"text": "你好", "voice_id": "f5-default", "parameters": {}, "output": {"format": "wav"}},
    )

    assert response.status_code == 200
