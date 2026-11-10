from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.exceptions import GatewayError, ProviderRequestError
from app.dependencies import get_provider_registry


router = APIRouter()


class DesignRequestBody(BaseModel):
    name: str
    instruction: str
    language: str = "zh"
    base_voice_id: str | None = None
    parameters: dict = Field(default_factory=dict)


def _error_response(exc: GatewayError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code or 400,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@router.post(
    "/{provider_id}/v1/design",
    tags=["04 Legacy Provider 旧接口"],
    summary="旧接口：声音设计",
    description=(
        "用自然语言描述创建音色档案。当前只有 VoxCPM2 实现："
        "instruction 会写入设计档案，合成时按 design 模式驱动模型。"
    ),
)
async def design(
    provider_id: str,
    body: DesignRequestBody,
    registry=Depends(get_provider_registry),
):
    try:
        provider = registry.get_provider(provider_id)
        if not provider.capabilities.design:
            raise ProviderRequestError(
                f"供应商 [{provider_id}] 没有声明声音设计能力",
                details={"provider_id": provider_id},
                status_code=404,
            )
        instruction = (body.instruction or "").strip()
        if not instruction:
            raise ProviderRequestError(
                "声音设计需要一段音色描述（instruction），不能为空",
                details={"provider_id": provider_id},
                status_code=400,
            )
        adapter = registry.get_adapter(provider_id)
        return await adapter.design(
            provider,
            name=body.name,
            instruction=instruction,
            language=body.language,
            base_voice_id=body.base_voice_id,
            parameters=body.parameters,
        )
    except GatewayError as exc:
        return _error_response(exc)
