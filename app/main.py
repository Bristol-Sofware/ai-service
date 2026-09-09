"""
Production IVR AI Voice Agent — FastAPI entry point.

Run with:
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

Twilio TwiML should point at:
    <Response><Connect><Stream url="wss://yourdomain/ws/media-stream/{call_id}" /></Connect></Response>
"""
import logging
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI


def _configure_logging() -> None:
    """
    Wire structlog → stdlib logging → stdout so every INFO+ log is visible
    in the uvicorn terminal window with a readable timestamp + level prefix.
    """
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=logging.INFO,
        force=True,
    )
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="%H:%M:%S", utc=False),
            structlog.dev.ConsoleRenderer(colors=True),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )


_configure_logging()

from config import settings
from api.routes import calls, recordings, health
from websocket.handler import router as ws_router
from infrastructure.openai import startup as openai_startup, shutdown as openai_shutdown
from infrastructure.redis.session_store import store as session_store
import uvicorn

logger = structlog.get_logger()

_dispatch_consumer = None
_result_publisher = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _dispatch_consumer, _result_publisher

    # ── startup ────────────────────────────────────────────────────────────
    Path("logs/recordings").mkdir(parents=True, exist_ok=True)

    await openai_startup(
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        max_connections=settings.HTTP_MAX_CONNECTIONS,
        keepalive=settings.HTTP_KEEPALIVE_CONNECTIONS,
    )
    await session_store.startup(
        redis_url=settings.REDIS_URL,
        ttl=settings.SESSION_TTL_SECONDS,
    )

    # ── RabbitMQ result publisher ──────────────────────────────────────────
    from infrastructure.rabbitmq.publisher import CallResultPublisher
    import services.claim_status_service as cs_svc

    _result_publisher = CallResultPublisher()
    _result_publisher.connect()
    cs_svc._publisher = _result_publisher

    # ── RabbitMQ dispatch consumer (background thread) ─────────────────────
    # Capture the running event loop BEFORE spawning the thread so the
    # consumer can use asyncio.run_coroutine_threadsafe to call the async
    # SessionStore from its sync pika callback.
    import asyncio
    from infrastructure.rabbitmq.consumer import CallDispatchConsumer

    _dispatch_consumer = CallDispatchConsumer()
    _dispatch_consumer._loop = asyncio.get_running_loop()
    consumer_thread = threading.Thread(
        target=_dispatch_consumer.start,
        daemon=True,
        name="ivr-dispatch-consumer",
    )
    consumer_thread.start()

    logger.info(
        "startup.ready",
        stt=settings.STT_MODEL,
        llm=settings.LLM_MODEL,
        tts=settings.TTS_MODEL,
        silence_ms=settings.SILENCE_MS_TO_END_UTTERANCE,
        max_concurrent_calls=settings.AI_MAX_CONCURRENT_CALLS,
    )

    yield

    # ── shutdown ───────────────────────────────────────────────────────────
    if _dispatch_consumer:
        _dispatch_consumer.stop()
    if _result_publisher:
        _result_publisher.close()
    await openai_shutdown()
    await session_store.shutdown()
    logger.info("shutdown.complete")


app = FastAPI(
    title="IVR AI Voice Agent",
    version="2.0.0",
    lifespan=lifespan,
)

app.include_router(ws_router)
app.include_router(calls.router)
app.include_router(recordings.router)
app.include_router(health.router)

if __name__ == "__main__":
    try:
        uvicorn.run("main:app", host="0.0.0.0", port=int(settings.PORT), reload=True, workers=1)
    except Exception as e:
        logger.error("startup.failed", error=str(e))
