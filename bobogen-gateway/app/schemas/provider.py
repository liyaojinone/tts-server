from typing import Literal

from pydantic import BaseModel, Field


class RuntimeConfig(BaseModel):
    root_dir: str
    cwd: str
    command: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    launch_mode: Literal["process", "external"] = "process"
    startup_timeout_ms: int = 90000
    request_timeout_ms: int = 180000
    idle_shutdown_seconds: int = 0


class NetworkConfig(BaseModel):
    host: str
    port: int
    base_url: str
    healthcheck_path: str = "/health"


class CapabilityConfig(BaseModel):
    voices: bool = True
    synthesize: bool = True
    clone: bool = False
    # 声音设计（自然语言描述生成音色档案）。只有 VoxCPM 声明，其他服务
    # 没有 /v1/design 实现，声明了会让客户端长出必然 404 的入口。
    design: bool = False
    stream: bool = False


class VoiceConfig(BaseModel):
    voice_id: str
    name: str
    language: list[str] = Field(default_factory=list)
    gender: str | None = None
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)


class ProviderConfig(BaseModel):
    provider_id: str
    model_id: str | None = None
    provider_type: str
    display_name: str
    enabled: bool = True
    tasks: list[str] = Field(default_factory=list)
    runtime: RuntimeConfig
    network: NetworkConfig
    capabilities: CapabilityConfig
    voices: list[VoiceConfig] = Field(default_factory=list)
    mapping: dict = Field(default_factory=dict)
