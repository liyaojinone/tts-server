import os

from starlette.concurrency import run_in_threadpool

from bobogen_service_kit.app import create_service_app

from app.handler import F5TTSHandler


def create_app(test_mode: bool = False):
    handler = F5TTSHandler(test_mode=test_mode)
    app = create_service_app(
        "f5tts-service",
        handler,
        api_key=os.environ.get("BOBOGEN_API_KEY") or os.environ.get("LOCAL_TTS_API_KEY"),
    )

    @app.post("/v1/warmup")
    async def warmup():
        # 首次加载会同步下载/加载权重（可能数分钟），放到线程池避免阻塞 /v1/health
        return await run_in_threadpool(handler.warmup)

    return app
