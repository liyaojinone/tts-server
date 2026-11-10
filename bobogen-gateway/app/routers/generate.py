from io import BytesIO
import json
import logging
import math
from pathlib import Path
import struct
import time
import wave

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from app.core.exceptions import GatewayError
from app.dependencies import get_process_manager, get_provider_registry
from app.schemas.error import ErrorResponse
from app.schemas.generate import GenerateRequest, ModelInfo
from app.schemas.generate_catalog import (
    GenerateSchemaValidationError,
    generate_json_openapi_examples,
    schema_payload_for_model,
    validate_generate_request_schema,
)
from app.schemas.voice import VoiceResponse
from app.services.file_inputs import cleanup_temp_files, resolve_generation_files
from app.services.generate_result import JsonResult


router = APIRouter()
logger = logging.getLogger("bobogen_gateway.generate")
LOG_FILE = Path("logs") / "gateway.log"


def _shorten(value: str, limit: int = 360) -> str | dict:
    if value.startswith("data:"):
        return {"kind": "data-uri", "length": len(value)}
    if len(value) <= limit:
        return value
    return {"preview": value[:limit], "length": len(value)}


def _sanitize(value, key: str = ""):
    if isinstance(value, (bytes, bytearray)):
        return {"kind": "bytes", "length": len(value)}
    if isinstance(value, str):
        if key.lower() in {"data", "audio", "content", "bytes", "blob"}:
            return _shorten(value, limit=120)
        return _shorten(value)
    if isinstance(value, dict):
        return {item_key: _sanitize(item_value, item_key) for item_key, item_value in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if hasattr(value, "model_dump"):
        return _sanitize(value.model_dump(mode="json"))
    return value


def _describe_audio_bytes(content: bytes, content_type: str) -> dict:
    summary = {"contentType": content_type, "bytes": len(content)}
    if not content.startswith(b"RIFF"):
        return summary
    try:
        with wave.open(BytesIO(content), "rb") as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            frames = wav.getnframes()
            frame_bytes = wav.readframes(frames)
    except (EOFError, wave.Error) as exc:
        summary["wavError"] = str(exc)
        return summary

    summary.update(
        {
            "format": "wav",
            "channels": channels,
            "sampleRate": sample_rate,
            "sampleWidth": sample_width,
            "frames": frames,
            "durationSeconds": round(frames / sample_rate, 3) if sample_rate else None,
        }
    )

    peak = 0.0
    sum_squares = 0.0
    sample_count = 0
    if sample_width == 2:
        for (sample,) in struct.iter_unpack("<h", frame_bytes[: len(frame_bytes) - (len(frame_bytes) % 2)]):
            normalized = sample / 32768.0
            peak = max(peak, abs(normalized))
            sum_squares += normalized * normalized
            sample_count += 1
    elif sample_width == 4:
        for (sample,) in struct.iter_unpack("<i", frame_bytes[: len(frame_bytes) - (len(frame_bytes) % 4)]):
            normalized = sample / 2147483648.0
            peak = max(peak, abs(normalized))
            sum_squares += normalized * normalized
            sample_count += 1
    elif sample_width == 1:
        for sample in frame_bytes:
            normalized = (sample - 128) / 128.0
            peak = max(peak, abs(normalized))
            sum_squares += normalized * normalized
            sample_count += 1

    if sample_count:
        summary["peak"] = round(peak, 6)
        summary["rms"] = round(math.sqrt(sum_squares / sample_count), 6)
        summary["silent"] = peak == 0
    return summary


def _describe_generate_result(result) -> dict:
    if isinstance(result, JsonResult):
        return {
            "contentType": "application/json",
            "keys": sorted(result.payload.keys()),
        }
    return _describe_audio_bytes(result.content, result.content_type)


def _emit_generate_log(event: str, payload: dict) -> None:
    line = f"{event} {json.dumps(payload, ensure_ascii=False, sort_keys=True)}"
    logger.info(line)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as file:
            file.write(line + "\n")
    except OSError:
        logger.debug("failed to append gateway generate log", exc_info=True)


def _error_response(status_code: int, code: str, message: str, details: dict | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details or {}}},
    )


def _gateway_error_status(exc: GatewayError) -> int:
    if exc.status_code is not None:
        return exc.status_code
    if exc.code in {"MODEL_NOT_FOUND", "PROVIDER_NOT_FOUND"}:
        return 404
    if exc.code == "PROVIDER_DISABLED":
        return 403
    if exc.code in {"PROVIDER_EXTERNAL_START_REQUIRED", "PROVIDER_START_TIMEOUT", "PROVIDER_UNAVAILABLE"}:
        return 503
    return 400


def _outputs_for_tasks(tasks: list[str]) -> list[str]:
    if any(task.startswith("asr.") or task in {"audio.align", "audio.diarize"} for task in tasks):
        return ["application/json"]
    if any(task.startswith("tts.") or task.startswith("audio.") for task in tasks):
        return ["audio/wav"]
    return []


_SPEED_CONTROL = {"supported": True, "min": 0.5, "max": 2.0, "step": 0.1, "default": 1.0}
# index-tts-service 的 handler 会对成品做语速/音高/音量后处理（不是引擎原生），
# 因此它三项都能调，量程以客户端既有滑杆为准。
_FULL_CONTROLS = {
    "speed": _SPEED_CONTROL,
    "pitch": {"supported": True, "min": -12, "max": 12, "step": 1, "default": 0},
    "volume": {"supported": True, "min": 0.1, "max": 2.0, "step": 0.1, "default": 1.0},
}
# CosyVoice2 / F5-TTS / GPT-SoVITS 的 handler 只把 speed 传给推理，
# 完全不读 pitch / volume；声明支持只会让界面长出一个改了没反应的滑杆。
_SPEED_ONLY_CONTROLS = {
    "speed": _SPEED_CONTROL,
    "pitch": {"supported": False},
    "volume": {"supported": False},
}
# VoxCPM2 的 generate() 不接受任何速度类参数，三项都没有通道。
_NO_CONTROLS = {
    "speed": {"supported": False},
    "pitch": {"supported": False},
    "volume": {"supported": False},
}
_PROVIDER_CONTROLS = {
    "indextts": _FULL_CONTROLS,
    "cosyvoice": _SPEED_ONLY_CONTROLS,
    "f5-tts": _SPEED_ONLY_CONTROLS,
    "gptsovits": _SPEED_ONLY_CONTROLS,
    "voxcpm": _NO_CONTROLS,
}


def _capabilities_for_provider(provider) -> dict:
    capabilities = {
        "reference_audio": provider.capabilities.synthesize,
        "emotion_reference_audio": provider.provider_type in {"indextts"},
        # 只有真正读取 instruction 的服务才声明：voxcpm 用它做声音设计，
        # indextts 用它做文本情感；CosyVoice / F5 / GPT-SoVITS 的 handler
        # 根本不读这个字段，声明了只会让界面长出无效输入框。
        "instruction": provider.provider_type in {"voxcpm", "indextts"},
        "clone": provider.capabilities.clone,
        # 设计能力跟着 provider 配置走：目前只有 VoxCPM2 声明。
        "design": provider.capabilities.design,
        "stream": provider.capabilities.stream,
    }
    controls = _PROVIDER_CONTROLS.get(provider.provider_type)
    if controls is not None:
        capabilities["controls"] = controls
    if provider.provider_type == "indextts":
        # 服务层已把语义化情感参数翻译成引擎的 emo_vector / use_emo_text
        # （services/index-tts-service/app/emotion.py），这里把能力暴露给客户端。
        capabilities["emotion"] = {
            "enabled": True,
            "mode": "selection",
            "intensityControl": True,
            # parameter：服务层把标签翻成 8 维向量（零额外算力）
            # emotion_vector：客户端直接给 8 维数值，可混合多种情绪
            # reference_audio / voice_emotion_split：给一段情绪参考音频
            # 刻意不含 instruction：文本情感要走 Qwen 分类，每句多约 8 秒，
            # 自然语言指令由独立的 instruction 能力承担。
            "implementations": [
                "parameter",
                "emotion_vector",
                "reference_audio",
                "voice_emotion_split",
            ],
            # 顺序与官方 QwenEmotion.desired_vector_order 一致；neutral / fearful
            # 会在服务层归一化成 calm / afraid（见 app/emotion.py 的 _LABEL_INDEX）。
            # 不下发的话，客户端只能靠静态兜底列表，和模型真实能力容易漂移。
            "availableEmotions": [
                "happy",
                "angry",
                "sad",
                "fearful",
                "disgusted",
                "melancholic",
                "surprised",
                "neutral",
            ],
            # 8 维向量的维度契约，客户端据此渲染滑杆顺序，不在前端硬编码
            "vector": {
                "dimension": 8,
                "order": [
                    "happy",
                    "angry",
                    "sad",
                    "afraid",
                    "disgusted",
                    "melancholic",
                    "surprised",
                    "calm",
                ],
                "maxSum": 0.8,
            },
            # 情绪强度：服务层把它落到引擎的 emo_alpha。四档实现都吃这个值，
            # 但默认值不同——标签/向量档一直是 1.0（保持既有成品不变），
            # 情绪参考音频档对齐官方 WebUI 的 0.65（官方认为 1.0 偏满）。
            "intensity": {
                "min": 0.0,
                "max": 1.0,
                "step": 0.01,
                "defaults": {
                    "parameter": 1.0,
                    "emotion_vector": 1.0,
                    "reference_audio": 0.65,
                    "voice_emotion_split": 0.65,
                    "instruction": 1.0,
                },
            },
        }
        # 读音表：客户端把命中的词条转成大写拼音，随请求放到 parameters.extra.glossary，
        # 服务层在文本归一化阶段临时挂到引擎的 term_glossary，不落盘、不跨请求。
        capabilities["pronunciationDict"] = True
        capabilities["pronunciation"] = {
            "enabled": True,
            "delivery": "request-glossary",
            "alphabets": ["pinyin"],
            "format": "pinyin-tone-digit",
            "case": "upper",
            "scopes": ["inline", "project", "block"],
            "note": "读法写成逐字拼音加声调数字，如 重庆 -> CHONG2QING4；IPA 与 SSML 不被引擎支持。",
        }
    if provider.provider_type == "voxcpm":
        # VoxCPM2 的 instruction 是自然语言风格描述，服务层去掉括号后拼成
        # "(描述)文本" 前缀交给引擎；它不是标签选择，所以要声明 freeform。
        capabilities["instructionMode"] = "freeform"
        capabilities["instructionExamples"] = [
            "A young woman, gentle and sweet voice",
            "slightly faster, cheerful tone",
            "低沉沙哑的中年男声，语速偏慢",
        ]
        # 界面占位提示也跟着声明走，避免 Hub TTS 页对所有模型都显示 IndexTTS 的
        # "用低沉的语调缓慢讲述" 这类情感向文案。
        capabilities["instructionPlaceholder"] = (
            "例如：A young woman, gentle and sweet voice（用自然语言描述音色与风格）"
        )
        # 引擎实际支持 30 语种 + 9 种中文方言，客户端 LanguageType 联合类型只认识其中
        # 一部分；这里取两个集合的交集，客户端不认识的语言码不声明，避免下拉框里
        # 出现选了也没用的选项。
        capabilities["languages"] = [
            "zh",
            "en",
            "ja",
            "ko",
            "fr",
            "de",
            "es",
            "pt",
            "it",
            "ru",
            "ar",
            "hi",
            "th",
            "vi",
            "id",
            "tr",
            "nl",
            "pl",
            "ro",
            "el",
            "cs",
            "fi",
            "uk",
            "yue",
        ]
        # VoxCPM2 原生输出 48kHz；旧客户端按 32kHz 兜底会多做一次重采样，音质白损。
        capabilities["sampleRate"] = 48000
        # Ultimate Cloning 对应 parameters.extra.use_prompt_as_reference：参考音频 +
        # 其转写文本走官方 CLI 的 --prompt-text 模式，比普通克隆多一段续说上下文。
        capabilities["ultimateCloning"] = True
        # 刻意不声明 emotion 能力对象：引擎没有情感参数，风格只能走 instruction。
    if provider.provider_type == "tiger-dnr":
        capabilities.update(
            {
                "separation": True,
                "async_jobs": True,
                "artifact_roles": ["dialogue", "background"],
            }
        )
    return capabilities


def _model_info(model_id: str, provider, tasks: list[str]) -> ModelInfo:
    voices = [
        VoiceResponse(
            voice_id=voice.voice_id,
            name=voice.name,
            language=voice.language,
            gender=voice.gender,
            description=voice.description,
            tags=voice.tags,
            metadata=voice.metadata,
        )
        for voice in provider.voices
    ]
    return ModelInfo(
        id=model_id,
        name=provider.display_name,
        provider_id=provider.provider_id,
        tasks=tasks,
        outputs=_outputs_for_tasks(tasks),
        enabled=provider.enabled,
        voices=voices,
        capabilities=_capabilities_for_provider(provider),
        **schema_payload_for_model(model_id, tasks),
    )


async def _parse_generate_request(http_request: Request) -> tuple[GenerateRequest, dict]:
    content_type = http_request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        form = await http_request.form()
        request_json = str(form.get("request") or "{}")
        uploads = {
            key: value
            for key, value in form.items()
            if hasattr(value, "filename") and hasattr(value, "read")
        }
        return GenerateRequest.model_validate_json(request_json), uploads

    return GenerateRequest.model_validate(await http_request.json()), {}


@router.get(
    "/v1/models",
    tags=["01 Models"],
    summary="列出可生成模型",
    description="返回 Gateway 当前加载的模型、任务能力、输出格式和动态参数 schema 摘要。",
)
async def list_models(registry=Depends(get_provider_registry)):
    return {
        "models": [
            _model_info(model_id, provider, tasks).model_dump()
            for model_id, provider, tasks in registry.list_models()
        ]
    }


@router.get(
    "/v1/models/{model_id}",
    tags=["01 Models"],
    summary="查看模型详情与动态参数",
    description="返回指定模型的输入参数、生成参数、输出参数 JSON Schema 和示例请求。Postman/Apifox 可用这些字段构建调参界面。",
)
async def get_model(model_id: str, registry=Depends(get_provider_registry)):
    try:
        provider = registry.get_provider_by_model(model_id)
    except GatewayError as exc:
        return _error_response(404, exc.code, exc.message, exc.details)
    return _model_info(model_id, provider, registry.get_model_tasks(provider)).model_dump()


@router.post(
    "/v1/generate",
    tags=["02 Generate 新统一接口"],
    summary="统一生成音频",
    description=(
        "BoboGen 新统一生成入口。请求外壳固定为 model/task/input/parameters/output，"
        "不同模型的 input 和 parameters 通过 `/v1/models/{model_id}` 暴露动态 JSON Schema。"
    ),
    responses={
        200: {
            "description": "生成成功，返回 WAV 二进制音频。",
            "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}},
        },
        400: {"model": ErrorResponse, "description": "请求结构、任务或动态参数无效。"},
        404: {"model": ErrorResponse, "description": "模型或 provider 不存在。"},
        503: {"model": ErrorResponse, "description": "provider 未启动、不可用或需要外部启动。"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["model", "task", "input"],
                        "properties": {
                            "model": {"type": "string"},
                            "task": {"type": "string"},
                            "input": {"type": "object"},
                            "parameters": {"type": "object"},
                            "output": {"type": "object"},
                        },
                    },
                    "examples": generate_json_openapi_examples(),
                },
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["request"],
                        "properties": {
                            "request": {
                                "type": "string",
                                "description": "JSON 字符串，结构同 application/json 请求体。",
                            },
                            "ref_audio": {"type": "string", "format": "binary"},
                        },
                    },
                    "encoding": {"ref_audio": {"contentType": "audio/wav"}},
                },
            },
        }
    },
)
async def generate(
    http_request: Request,
    registry=Depends(get_provider_registry),
    manager=Depends(get_process_manager),
):
    cleanups = []
    started_at = time.perf_counter()
    try:
        request, uploads = await _parse_generate_request(http_request)
        _emit_generate_log(
            "generate.request",
            {
                "model": request.model,
                "task": request.task,
                "input": _sanitize(request.input),
                "parameters": _sanitize(request.parameters),
                "output": _sanitize(request.output),
                "uploadFields": sorted(uploads.keys()),
            },
        )
        provider = registry.get_provider_by_model(request.model)
        tasks = registry.get_model_tasks(provider)
        if request.task not in tasks:
            return _error_response(
                400,
                "UNSUPPORTED_TASK",
                f"Unsupported task for model: {request.task}",
                {"model": request.model, "task": request.task, "supported_tasks": tasks},
            )

        request = validate_generate_request_schema(request, tasks)
        request.input, input_cleanups = await resolve_generation_files(request.input, uploads)
        request.parameters, parameter_cleanups = await resolve_generation_files(request.parameters, uploads)
        cleanups.extend(input_cleanups)
        cleanups.extend(parameter_cleanups)

        await manager.ensure_started(provider.provider_id)
        adapter = registry.get_adapter(provider.provider_id)
        result = await adapter.generate(provider, request)
        _emit_generate_log(
            "generate.response",
            {
                "model": request.model,
                "task": request.task,
                "providerId": provider.provider_id,
                "elapsedMs": round((time.perf_counter() - started_at) * 1000, 1),
                "result": _describe_generate_result(result),
                "durationSeconds": getattr(result, "duration_seconds", None),
                "sampleRate": getattr(result, "sample_rate", None),
            },
        )
    except ValidationError as exc:
        return _error_response(400, "INVALID_REQUEST", "Request validation failed", {"errors": exc.errors()})
    except GenerateSchemaValidationError as exc:
        return _error_response(400, "INVALID_REQUEST", str(exc), {"errors": exc.errors})
    except GatewayError as exc:
        return _error_response(_gateway_error_status(exc), exc.code, exc.message, exc.details)
    except ValueError as exc:
        return _error_response(400, "INVALID_REQUEST", str(exc))
    finally:
        cleanup_temp_files(cleanups)

    headers = {
        "X-Provider-Id": provider.provider_id,
        "X-Model-Id": request.model,
        "X-Task": request.task,
    }
    if isinstance(result, JsonResult):
        headers.update(result.headers)
        return JSONResponse(content=result.payload, headers=headers)
    if result.duration_seconds is not None:
        headers["X-Audio-Duration"] = str(result.duration_seconds)
    if result.sample_rate is not None:
        headers["X-Sample-Rate"] = str(result.sample_rate)
    return Response(content=result.content, media_type=result.content_type, headers=headers)
