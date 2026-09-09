"""Recording webhook — Twilio POSTs here when a recording is ready."""
from pathlib import Path

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from config import settings
from services import claim_status_service
from api.routes.calls import validate_twilio_signature

logger = structlog.get_logger()
router = APIRouter()

RECORDINGS_DIR = Path("logs") / "recordings"


@router.post("/recordings/callback")
async def recording_callback(
    request: Request,
    _: None = Depends(validate_twilio_signature),
):
    form = await request.form()
    call_sid = form.get("CallSid", "")
    recording_url = str(form.get("RecordingUrl", ""))
    status = form.get("RecordingStatus", "")
    duration = form.get("RecordingDuration", "")

    logger.info(
        "recording.callback",
        call_sid=call_sid,
        status=status,
        duration_s=duration,
    )

    if status != "completed" or not recording_url:
        return JSONResponse({"status": "ignored"})

    mp3_url = recording_url if recording_url.endswith(".mp3") else recording_url + ".mp3"
    local_path = str(RECORDINGS_DIR / f"{call_sid}.mp3")

    # Attach recording URL to the active session and publish a patch message
    # to the backend. The main result was published at finalization (often
    # before Twilio POSTs this callback), so recording_url would be null
    # without this separate update.
    await claim_status_service.update_recording_url(call_sid, mp3_url)
    await claim_status_service.publish_recording_update(call_sid, mp3_url)

    try:
        import httpx
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        total_bytes = 0
        async with httpx.AsyncClient(timeout=120.0) as client:
            async with client.stream(
                "GET",
                mp3_url,
                auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
            ) as resp:
                resp.raise_for_status()
                with open(local_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        f.write(chunk)
                        total_bytes += len(chunk)
        logger.info("recording.saved", path=local_path, bytes=total_bytes)
    except Exception as exc:
        logger.error("recording.download_failed", call_sid=call_sid, error=str(exc))
        local_path = None

    return JSONResponse({"status": "ok", "local_path": local_path})
