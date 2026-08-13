"""
Production IVR AI Voice Agent — FastAPI entry point.

Run with:
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

Twilio TwiML should point at:
    <Response><Connect><Stream url="wss://yourdomain/ws/media-stream/{call_id}" /></Connect></Response>
"""
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI

from config import settings
from api.routes import calls, recordings, health
from websocket.handler import router as ws_router
from infrastructure.openai import startup as openai_startup, shutdown as openai_shutdown
from infrastructure.redis.session_store import store as session_store
from infrastructure.rabbitmq.consumer import CallJobConsumer
import uvicorn

logger = structlog.get_logger()

_job_consumer = CallJobConsumer()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── startup ────────────────────────────────────────────────────────────
    Path("logs/recordings").mkdir(parents=True, exist_ok=True)

    await openai_startup(
        api_key=settings.LLM_API_KEY,
        max_connections=settings.HTTP_MAX_CONNECTIONS,
        keepalive=settings.HTTP_KEEPALIVE_CONNECTIONS,
    )
    await session_store.startup(
        redis_url=settings.REDIS_URL,
        ttl=settings.SESSION_TTL_SECONDS,
    )

    # Start RabbitMQ call-job consumer in a daemon thread
    _consumer_thread = threading.Thread(
        target=_job_consumer.start,
        name="rabbitmq-job-consumer",
        daemon=True,
    )
    _consumer_thread.start()

    logger.info(
        "startup.ready",
        stt=settings.STT_MODEL,
        llm=settings.LLM_MODEL,
        tts=settings.TTS_MODEL,
        silence_ms=settings.SILENCE_MS_TO_END_UTTERANCE,
    )

    yield

    # ── shutdown ───────────────────────────────────────────────────────────
    _job_consumer.stop()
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
        uvicorn.run("main:app", host="0.0.0.0", port=int(settings.PORT), reload=True,workers=1)
    except Exception as e:
                print(f"An error occurred: {e}", "error", 0)