"""Health and readiness endpoints."""
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from config import settings

router = APIRouter()
_start_time = time.time()


@router.get("/health")
async def health():
    return {"status": "ok", "uptime_s": round(time.time() - _start_time, 1)}


@router.get("/health/ready")
async def ready():
    from app.infrastructure.openai import _client
    if _client is None:
        return JSONResponse({"status": "not_ready", "reason": "openai_client_not_initialized"}, status_code=503)
    return {"status": "ready", "stt_model": settings.STT_MODEL, "llm_model": settings.LLM_MODEL, "tts_model": settings.TTS_MODEL}
