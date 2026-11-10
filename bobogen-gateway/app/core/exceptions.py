class GatewayError(Exception):
    code = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str,
        details: dict | None = None,
        status_code: int | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        self.status_code = status_code


class ProviderNotFoundError(GatewayError):
    code = "PROVIDER_NOT_FOUND"


class ModelNotFoundError(GatewayError):
    code = "MODEL_NOT_FOUND"


class ProviderDisabledError(GatewayError):
    code = "PROVIDER_DISABLED"


class ProviderStartTimeoutError(GatewayError):
    code = "PROVIDER_START_TIMEOUT"


class ProviderExternalStartRequiredError(GatewayError):
    code = "PROVIDER_EXTERNAL_START_REQUIRED"


class ProviderUnavailableError(GatewayError):
    code = "PROVIDER_UNAVAILABLE"


class ProviderRequestError(GatewayError):
    """上游模型服务返回了错误状态码。

    以往 httpx 的 raise_for_status() 异常会直接冒到 ASGI，客户端只能看到
    21 字节的 "Internal Server Error"，丢掉了上游的真实原因（例如
    index-tts-service 的 "unsupported format"）。这里把上游状态码与响应体
    一起带出去，便于客户端和日志定位。
    """

    code = "PROVIDER_REQUEST_FAILED"
