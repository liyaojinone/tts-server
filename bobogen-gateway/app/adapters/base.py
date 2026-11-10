from dataclasses import dataclass, field
import json as _json

import httpx

from app.core.exceptions import ProviderRequestError
from app.schemas.generate import GenerateRequest
from app.schemas.synthesize import UnifiedSynthesizeRequest
from app.schemas.voice import VoiceResponse, VoicesResponse
from app.services.audio_service import AudioResult


@dataclass
class MappedRequest:
    path: str
    method: str = "POST"
    json: dict = field(default_factory=dict)
    files: dict | None = None


class BaseProviderAdapter:
    provider_type = "base"

    def build_request(self, request: UnifiedSynthesizeRequest) -> MappedRequest:
        raise NotImplementedError

    def build_synthesize_request_from_generate(self, request: GenerateRequest) -> UnifiedSynthesizeRequest:
        if request.task != "tts.speech":
            raise ValueError(f"Unsupported generation task: {request.task}")

        parameters = dict(request.parameters)
        extra = dict(parameters.pop("extra", {}) or {})
        synthesize_fields = {
            "speed",
            "pitch",
            "volume",
            "emotion",
            "emotion_intensity",
            "instruction",
            "reference_audio",
            "reference_text",
        }
        synthesize_parameters = {
            key: parameters.pop(key)
            for key in list(parameters.keys())
            if key in synthesize_fields
        }
        extra.update(parameters)
        synthesize_parameters["extra"] = extra

        return UnifiedSynthesizeRequest(
            text=str(request.input.get("text", "")),
            voice_id=str(request.input.get("voice") or request.input.get("voice_id") or ""),
            language=request.input.get("language"),
            parameters=synthesize_parameters,
            output={
                "format": request.output.format,
                "sample_rate": request.output.sample_rate,
            },
        )

    async def list_voices(self, provider):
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
        return VoicesResponse(voices=voices, total=len(voices))

    async def synthesize(self, provider, request: UnifiedSynthesizeRequest, files=None) -> AudioResult:
        mapped = self.build_request(request)
        timeout = provider.runtime.request_timeout_ms / 1000
        async with httpx.AsyncClient(base_url=provider.network.base_url, timeout=timeout, trust_env=False) as client:
            if files:
                # multipart: 包装 JSON 为 "request" 表单字段，加上文件字段
                data = {"request": _json.dumps(mapped.json)}
                response = await client.request(mapped.method, mapped.path, data=data, files=files)
            else:
                response = await client.request(mapped.method, mapped.path, json=mapped.json)
            if response.status_code >= 400:
                upstream_body = (response.text or "").strip()
                upstream_status = response.status_code
                raise ProviderRequestError(
                    f"模型服务返回 HTTP {upstream_status}: {upstream_body[:400] or '无响应体'}",
                    details={
                        "provider_id": provider.provider_id,
                        "upstream_status": upstream_status,
                        "upstream_body": upstream_body[:800],
                        "upstream_path": mapped.path,
                    },
                    # 4xx 是调用参数/格式问题，原样透传；5xx 视为上游不可用
                    status_code=upstream_status if upstream_status < 500 else 502,
                )
        return AudioResult(
            content=response.content,
            content_type=response.headers.get("content-type", "application/octet-stream"),
            duration_seconds=float(response.headers["x-audio-duration"]) if "x-audio-duration" in response.headers else None,
            sample_rate=int(response.headers["x-sample-rate"]) if "x-sample-rate" in response.headers else None,
        )

    async def generate(self, provider, request: GenerateRequest) -> AudioResult:
        synthesize_request = self.build_synthesize_request_from_generate(request)
        return await self.synthesize(provider, synthesize_request)

    async def healthcheck(self, provider) -> bool:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.get(f"{provider.network.base_url}{provider.network.healthcheck_path}")
            return response.status_code == 200

    async def clone(self, provider, audio, voice_id=None, text="", name="", language="zh", emotion=""):
        async with httpx.AsyncClient(base_url=provider.network.base_url, timeout=30.0, trust_env=False) as client:
            files = {"audio": (audio.filename, await audio.read(), audio.content_type or "audio/wav")}
            data = {
                "voice_id": voice_id or "",
                "text": text,
                "name": name,
                "language": language,
                "emotion": emotion,
            }
            response = await client.post("/v1/clone", files=files, data=data)
            response.raise_for_status()
        return response.json()

    async def design(
        self,
        provider,
        *,
        name: str,
        instruction: str,
        language: str = "zh",
        base_voice_id: str | None = None,
        parameters: dict | None = None,
    ):
        """代理 voice design。服务层 /v1/design 收 JSON（DesignRequest）：
        {base_voice_id, name, parameters:{instruction, language, ...}}。"""
        merged_parameters = dict(parameters or {})
        merged_parameters.setdefault("instruction", instruction)
        merged_parameters.setdefault("language", language)
        async with httpx.AsyncClient(base_url=provider.network.base_url, timeout=60.0, trust_env=False) as client:
            response = await client.post(
                "/v1/design",
                json={
                    "base_voice_id": base_voice_id,
                    "name": name,
                    "parameters": merged_parameters,
                },
            )
            if response.status_code >= 400:
                upstream_body = (response.text or "").strip()
                raise ProviderRequestError(
                    f"模型服务声音设计失败 HTTP {response.status_code}: {upstream_body[:400] or '无响应体'}",
                    details={
                        "provider_id": provider.provider_id,
                        "upstream_status": response.status_code,
                        "upstream_body": upstream_body[:800],
                        "upstream_path": "/v1/design",
                    },
                    status_code=response.status_code if response.status_code < 500 else 502,
                )
        return response.json()
