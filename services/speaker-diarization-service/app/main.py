import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from pydantic import ValidationError

from app.handler import (
    InvalidAudioError,
    SpeakerDiarizationHandler,
    business_error_message,
)
from bobogen_protocol.models import GenerateRequest


def _error_response(status_code: int, code: str, message: str, details: dict | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details or {}}},
    )


def create_app(test_mode: bool = False):
    app = FastAPI(title="speaker-diarization-service", version="0.1.0")
    handler = SpeakerDiarizationHandler(test_mode=test_mode)
    api_key = os.environ.get("BOBOGEN_API_KEY") or os.environ.get("LOCAL_TTS_API_KEY")

    async def ensure_authorized(request: Request):
        if not api_key:
            return None
        if request.headers.get("Authorization") != f"Bearer {api_key}":
            return _error_response(401, "UNAUTHORIZED", "Missing or invalid bearer token")
        return None

    @app.get("/v1/health")
    async def health(request: Request):
        unauthorized = await ensure_authorized(request)
        if unauthorized is not None:
            return unauthorized
        return handler.health()

    @app.post("/v1/warmup")
    async def warmup(request: Request):
        unauthorized = await ensure_authorized(request)
        if unauthorized is not None:
            return unauthorized
        try:
            return await run_in_threadpool(handler.warmup)
        except Exception as exc:
            return _error_response(503, "MODEL_UNAVAILABLE", str(exc))

    @app.post("/v1/diarize")
    async def diarize(http_request: Request):
        unauthorized = await ensure_authorized(http_request)
        if unauthorized is not None:
            return unauthorized
        try:
            request = GenerateRequest.model_validate(await http_request.json())
            return handler.diarize(request)
        except ValidationError as exc:
            return _error_response(400, "INVALID_REQUEST", "Request validation failed", {"errors": exc.errors()})
        except InvalidAudioError as exc:
            return _error_response(400, "INVALID_AUDIO", str(exc))
        except AssertionError as exc:
            # 双保险：模型 pipeline 里尚未包装的断言同样按输入问题返回 400
            return _error_response(400, "INVALID_AUDIO", business_error_message(exc))
        except ValueError as exc:
            return _error_response(400, "UNSUPPORTED_TASK", str(exc))
        except RuntimeError as exc:
            return _error_response(503, "MODEL_UNAVAILABLE", str(exc))

    return app
