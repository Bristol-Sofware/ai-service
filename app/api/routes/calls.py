"""
Claim-status + outbound call REST endpoints.

POST /calls/claim-status        — initiate an insurance IVR call
GET  /calls/{call_id}/result    — poll for extracted claim data
GET  /calls/{call_id}/recording — download local MP3 recording
GET  /calls/{call_id}/transcript — download formatted transcript as .txt
POST /calls/outbound            — generic outbound call
GET|POST /twiml/{call_id}       — TwiML webhook served to Twilio on answer
"""
import uuid
from pathlib import Path

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from config import settings
from domain.models.claim import ClaimStatusRequest
from services import claim_status_service, outbound_service
from infrastructure.redis.session_store import store as session_store

logger = structlog.get_logger()
router = APIRouter()

RECORDINGS_DIR = Path("logs") / "recordings"


async def validate_twilio_signature(request: Request) -> None:
    """Reject webhook calls whose X-Twilio-Signature does not verify."""
    validator = RequestValidator(settings.TWILIO_AUTH_TOKEN)
    signature = request.headers.get("X-Twilio-Signature", "")
    url = str(request.url)
    if request.method in ("POST", "PUT"):
        form = await request.form()
        params = dict(form)
    else:
        params = {}
    if not validator.validate(url, params, signature):
        logger.warning("twilio.invalid_signature", url=url)
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")


# ── Claim-status ──────────────────────────────────────────────────────────────

@router.post("/calls/claim-status")
async def initiate_claim_status(req: ClaimStatusRequest):
    call_id = await claim_status_service.create_session(req)

    twiml_url = f"{settings.PUBLIC_BASE_URL}/twiml/{call_id}"
    client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
    try:
        call = client.calls.create(
            to=req.insurance_phone_number,
            from_=settings.TWILIO_PHONE_NUMBER,
            url=twiml_url,
            record=True,
            recording_channels="mono",
            recording_status_callback=f"{settings.PUBLIC_BASE_URL}/recordings/callback",
            recording_status_callback_method="POST",
        )
    except Exception as exc:
        logger.error(
            "claim_status.twilio_create_failed",
            call_id=call_id,
            error=str(exc),
        )
        await claim_status_service.fail_session(call_id, [])
        raise HTTPException(status_code=502, detail=f"Failed to initiate Twilio call: {exc}")

    await claim_status_service.update_call_sid(call_id, call.sid)

    logger.info(
        "claim_status.call_initiated",
        call_id=call_id,
        call_sid=call.sid,
        insurance=req.insurance_name,
        to=req.insurance_phone_number,
    )
    return {"call_id": call_id, "call_sid": call.sid}


@router.get("/calls/{call_id}/result")
async def get_call_result(call_id: str):
    result = await claim_status_service.get_result(call_id)
    if result is None:
        raise HTTPException(status_code=404, detail="call_id not found")
    return result


@router.get("/calls/{call_id}/recording")
async def download_recording(call_id: str):
    """Serve the locally saved MP3 recording for a call.

    The Twilio recording URL requires Twilio credentials, so the recording
    callback downloads the file to logs/recordings/{call_sid}.mp3.
    The call_sid is persisted in a 7-day index so this works long after
    the short-lived call session expires.
    """
    # Prefer the long-lived index; fall back to the active session for in-flight calls.
    call_sid = await session_store.get_recording_index(call_id)
    if not call_sid:
        session = await claim_status_service.get_session(call_id)
        if not session:
            raise HTTPException(status_code=404, detail="Call not found.")
        call_sid = session.get("call_sid")
    if not call_sid:
        raise HTTPException(status_code=404, detail="No call SID recorded for this call.")

    local_path = RECORDINGS_DIR / f"{call_sid}.mp3"
    if not local_path.exists():
        raise HTTPException(status_code=404, detail="Recording not yet available — try again shortly.")

    return FileResponse(
        path=str(local_path),
        media_type="audio/mpeg",
        filename=f"recording_{call_id}.mp3",
        headers={"Content-Disposition": f'attachment; filename="recording_{call_id}.mp3"'},
    )


@router.get("/calls/{call_id}/transcript")
async def download_transcript(call_id: str):
    """Return the formatted call transcript as a downloadable .txt file.

    The transcript is persisted in a 7-day key so it remains downloadable
    long after the short-lived call session expires.
    """
    # Prefer the long-lived transcript key.
    transcript = await session_store.get_transcript(call_id)
    if not transcript:
        # Fall back to the active session result for very recent calls.
        session = await claim_status_service.get_session(call_id)
        if not session:
            raise HTTPException(status_code=404, detail="Call not found.")
        result = session.get("result") or {}
        transcript = result.get("formatted_transcript") or ""
        if not transcript:
            status = session.get("result_status", "pending")
            detail = (
                "Call still in progress — transcript not yet available."
                if status == "pending"
                else "No transcript available for this call."
            )
            raise HTTPException(status_code=404, detail=detail)

    return PlainTextResponse(
        content=transcript,
        headers={"Content-Disposition": f'attachment; filename="transcript_{call_id}.txt"'},
    )


# ── Outbound (generic) ────────────────────────────────────────────────────────

class OutboundCallRequest(BaseModel):
    to: str
    call_id: str | None = None
    greeting: str = "Hello, this is an automated call."


@router.post("/calls/outbound")
async def initiate_outbound(req: OutboundCallRequest):
    call_id = req.call_id or str(uuid.uuid4())
    outbound_service.store_greeting(call_id, req.greeting)
    twiml_url = f"{settings.PUBLIC_BASE_URL}/twiml/{call_id}"
    call_sid = outbound_service.dial(req.to, twiml_url)
    return {"call_id": call_id, "call_sid": call_sid}


# ── Twilio call status callback ───────────────────────────────────────────────
# Fires for calls that never connect (no-answer, busy, failed, canceled).
# These calls never open the WebSocket, so handler._finalize() is never called
# and active_calls.decrement() would never run — causing the concurrency
# counter to leak and the batch consumer to block indefinitely.
# Only these non-connected statuses are subscribed (status_callback_event);
# "completed" is deliberately excluded so _finalize() remains the sole
# decrement path for calls that did connect.

_NO_CONNECT_STATUSES = {"no-answer", "busy", "failed", "canceled"}


@router.post("/calls/status/{call_id}")
async def call_status_callback(call_id: str, request: Request):
    form = await request.form()
    call_status = str(form.get("CallStatus", ""))

    logger.info("twilio.call_status", call_id=call_id, status=call_status)

    if call_status in _NO_CONNECT_STATUSES:
        # Release the concurrency slot — the WebSocket will never open.
        from infrastructure.rabbitmq.consumer import active_calls
        active_calls.decrement()

        # Mark the session failed and publish the result to the backend so
        # the call doesn't stay PENDING and block the batch from completing.
        session = await claim_status_service.get_session(call_id)
        if session and session.get("result_status") == "pending":
            await claim_status_service.fail_session(call_id, [])

        logger.info(
            "twilio.call_never_connected",
            call_id=call_id,
            call_status=call_status,
        )

    return Response(content="", status_code=204)


# ── TwiML webhook ─────────────────────────────────────────────────────────────

@router.api_route("/twiml/{call_id}", methods=["GET", "POST"])
async def twiml_webhook(
    call_id: str,
    request: Request,
    _: None = Depends(validate_twilio_signature),
):
    ws_url = (
        settings.PUBLIC_BASE_URL
        .replace("https://", "wss://")
        .replace("http://", "ws://")
        + f"/ws/media-stream/{call_id}"
    )
    twiml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f'    <Stream url="{ws_url}" />\n'
        "  </Connect>\n"
        "</Response>"
    )
    logger.info("twiml.served", call_id=call_id, ws_url=ws_url)
    return Response(content=twiml, media_type="application/xml")
