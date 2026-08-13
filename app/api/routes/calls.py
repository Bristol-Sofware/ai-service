"""
Claim-status + outbound call REST endpoints.

POST /calls/claim-status   -- initiate an insurance IVR call
GET  /calls/{call_id}/result -- poll for extracted claim data
POST /calls/outbound       -- generic outbound call
GET|POST /twiml/{call_id}  -- TwiML webhook served to Twilio on answer
"""
import uuid

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from config import settings
from domain.models.claim import ClaimStatusRequest
from services import claim_status_service, outbound_service

logger = structlog.get_logger()
router = APIRouter()


# ---------------------------------------------------------------------------
# Twilio webhook signature validation dependency
# ---------------------------------------------------------------------------

async def validate_twilio_signature(request: Request) -> None:
    """
    FastAPI dependency that validates the X-Twilio-Signature header on every
    Twilio webhook / TwiML request.  Raises HTTP 403 if the signature is
    missing or invalid.

    Validation is skipped when TWILIO_AUTH_TOKEN is not configured so local
    development without real credentials still works.
    """
    auth_token = settings.TWILIO_AUTH_TOKEN
    if not auth_token:
        logger.warning("twilio_signature.skipped", reason="TWILIO_AUTH_TOKEN not set")
        return

    signature = request.headers.get("X-Twilio-Signature", "")
    url = str(request.url)

    params: dict = {}
    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        params = dict(form)

    validator = RequestValidator(auth_token)
    if not validator.validate(url, params, signature):
        logger.warning("twilio_signature.invalid", url=url)
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")


# Claim-status

@router.post("/calls/claim-status")
async def initiate_claim_status(req: ClaimStatusRequest):
    call_id = await claim_status_service.create_session(req)
    twiml_url = f"{settings.PUBLIC_BASE_URL}/twiml/{call_id}"
    client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
    call = client.calls.create(
        to=req.insurance_phone_number,
        from_=settings.TWILIO_PHONE_NUMBER,
        url=twiml_url,
        record=True,
        recording_channels="mono",
        recording_status_callback=f"{settings.PUBLIC_BASE_URL}/recordings/callback",
        recording_status_callback_method="POST",
    )
    await claim_status_service.update_call_sid(call_id, call.sid)
    logger.info("claim_status.call_initiated", call_id=call_id, call_sid=call.sid,
                insurance=req.insurance_name, to=req.insurance_phone_number)
    return {"call_id": call_id, "call_sid": call.sid}


@router.get("/calls/{call_id}/result")
async def get_call_result(call_id: str):
    result = await claim_status_service.get_result(call_id)
    if result is None:
        return {"error": "call_id not found"}
    return result


# Outbound (generic)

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


# TwiML webhook -- Twilio signature required

@router.api_route(
    "/twiml/{call_id}",
    methods=["GET", "POST"],
    dependencies=[Depends(validate_twilio_signature)],
)
async def twiml_webhook(call_id: str, request: Request):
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
