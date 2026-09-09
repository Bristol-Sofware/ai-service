"""
Claim-status business logic.

Wraps the session store (Redis / in-memory) so the WebSocket handler
and REST API both read/write through one consistent interface.

Redis layout per call_id:
  claim_data    — original request fields (for audit / replay)
  claim_context — structured ClaimContext dict (loaded once into CallSession)
  current_state — IVRState.value string (synced from CallSession after each turn)
  call_sid      — Twilio call SID (set after dial)
  recording_url — Twilio recording MP3 URL (set by recording callback)
  result_status — "pending" | "complete" | "failed"
  result        — ClaimStatusResult dict (set on complete/fail)
  dispatch      — backend dispatch metadata (only present for RabbitMQ-initiated calls)
"""
import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING

import structlog
from twilio.rest import Client

from config import settings
from domain.models.claim import ClaimStatusRequest, ClaimStatusResult
from infrastructure.redis.session_store import store
from services.summary_service import generate_call_summary
from utils.transcript import format_call_transcript

if TYPE_CHECKING:
    from infrastructure.rabbitmq.publisher import CallResultPublisher

logger = structlog.get_logger()

# Injected at startup by main.py lifespan.
# None → result publishing disabled (REST-initiated calls, or RabbitMQ unavailable).
_publisher: "CallResultPublisher | None" = None


async def create_session(req: ClaimStatusRequest) -> str:
    """Persist a new claim session and return its call_id."""
    from domain.models.claim_context import ClaimContext

    call_id = req.call_id or str(uuid.uuid4())
    ctx = ClaimContext.from_request(req)

    await store.set(
        call_id,
        {
            "claim_data": req.model_dump(),
            "claim_context": ctx.model_dump(),
            "current_state": "initial",
            "call_sid": None,
            "result_status": "pending",
            "result": None,
        },
    )
    logger.info(
        "claim_status.session_created",
        call_id=call_id,
        patient=req.patient_name,
        insurance=req.insurance_name,
        dos=req.procedure_date,
    )
    return call_id


async def get_session(call_id: str) -> dict | None:
    return await store.get(call_id)


async def update_call_sid(call_id: str, call_sid: str) -> None:
    await store.update(call_id, {"call_sid": call_sid})
    # Long-lived index so the recording endpoint works after the session TTL.
    await store.set_recording_index(call_id, call_sid)


async def update_ivr_state(call_id: str, state: Any) -> None:
    """Persist the current IVR state after each turn (fire-and-forget friendly)."""
    state_val = state.value if hasattr(state, "value") else str(state)
    await store.update(call_id, {"current_state": state_val})


async def complete_session(
    call_id: str, raw_transcript: list[dict], **claim_fields: Any
) -> None:
    result = ClaimStatusResult(
        call_id=call_id,
        status="complete",
        raw_transcript=raw_transcript,
        formatted_transcript=format_call_transcript(raw_transcript),
        **claim_fields,
    )
    session = await store.get(call_id)
    await store.update(
        call_id,
        {"result_status": "complete", "result": result.model_dump()},
    )
    # Long-lived transcript so downloads work after the session TTL.
    if result.formatted_transcript:
        await store.set_transcript(call_id, result.formatted_transcript)
    logger.info("claim_status.completed", call_id=call_id)
    await _maybe_publish(call_id, "completed", session, result)


async def fail_session(call_id: str, raw_transcript: list[dict]) -> None:
    result = ClaimStatusResult(
        call_id=call_id,
        status="failed",
        raw_transcript=raw_transcript,
        formatted_transcript=format_call_transcript(raw_transcript),
    )
    session = await store.get(call_id)
    await store.update(
        call_id,
        {"result_status": "failed", "result": result.model_dump()},
    )
    await _maybe_publish(call_id, "failed", session, result)


async def update_recording_url(call_sid: str, recording_url: str) -> None:
    """Called by the recording webhook to attach the URL to an active session."""
    call_id = await store.get_sid_index(call_sid)
    if not call_id:
        logger.warning("recording.no_session_for_sid", call_sid=call_sid)
        return
    await store.update(call_id, {"recording_url": recording_url})
    logger.info("recording.session_url_updated", call_sid=call_sid, call_id=call_id)


async def publish_recording_update(call_sid: str, recording_url: str) -> None:
    """Publish a recording-only update to the backend after the Twilio callback.

    The main result message is published at call finalization — often before
    Twilio POSTs the recording callback. This separate message lets the backend
    consumer patch the recording_url without reprocessing the whole result.
    """
    if _publisher is None:
        return
    call_id = await store.get_sid_index(call_sid)
    if not call_id:
        return
    session = await store.get(call_id)
    if not session:
        return
    dispatch = session.get("dispatch")
    if not dispatch:
        return  # REST-initiated call — no backend Calls row to patch

    result_msg = {
        "event": "call.recording",
        "call_id": dispatch.get("call_id"),
        "batch_id": dispatch.get("batch_id"),
        "recording_url": recording_url,
    }
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(None, _publisher.publish_result, result_msg)
    if not ok:
        logger.error("recording.publish_update_failed", call_sid=call_sid)


async def get_result(call_id: str) -> dict | None:
    session = await store.get(call_id)
    if not session:
        return None
    return session.get("result") or {"call_id": call_id, "status": session["result_status"]}


async def hangup(call_sid: str) -> None:
    """Hang up the Twilio call — runs in default executor to avoid blocking."""
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _hangup_sync, call_sid)


def _hangup_sync(call_sid: str) -> None:
    try:
        Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN).calls(
            call_sid
        ).update(status="completed")
        logger.info("claim_status.hung_up", call_sid=call_sid)
    except Exception as exc:
        logger.error("claim_status.hangup_failed", call_sid=call_sid, error=str(exc))


async def _maybe_publish(
    call_id: str,
    call_status: str,
    session: dict | None,
    result: ClaimStatusResult,
) -> None:
    """Publish to RabbitMQ only for dispatch-initiated calls (have dispatch metadata)."""
    if _publisher is None:
        return
    dispatch = (session or {}).get("dispatch")
    if not dispatch:
        return

    started_at_str = dispatch.get("started_at")
    call_duration: int | None = None
    if started_at_str:
        try:
            started_at = datetime.fromisoformat(started_at_str)
            call_duration = int((datetime.now(timezone.utc) - started_at).total_seconds())
        except Exception:
            pass

    _skip = {"call_id", "status", "raw_transcript", "formatted_transcript"}
    collected_fields = {
        k: v
        for k, v in result.model_dump().items()
        if k not in _skip and v is not None
    }

    # Re-key the claim status to match the template's root field_key.
    # The dispatch message carries the full template field list (with
    # parent_field_id) so we can identify the root field (no parent) and
    # store the status under the name the template designer chose (e.g.
    # "claim_status") rather than the ClaimStatusResult field name
    # ("disposition").
    template_fields = dispatch.get("template_fields", [])
    root_field_key = next(
        (tf["field_key"] for tf in template_fields if not tf.get("parent_field_id")),
        None,
    )
    if root_field_key and result.disposition:
        collected_fields[root_field_key] = result.disposition
        if root_field_key != "disposition":
            collected_fields.pop("disposition", None)

    summary_text, ai_additional_claim_info = await generate_call_summary(
        formatted_transcript=result.formatted_transcript,
        collected_fields=collected_fields,
        claim_context=(session or {}).get("claim_context"),
    )

    result_msg = {
        "call_id": dispatch.get("call_id"),
        "batch_id": dispatch.get("batch_id"),
        "call_code": dispatch.get("call_code"),
        "organization_id": dispatch.get("organization_id"),
        "call_status": call_status,
        "provider_call_sid": (session or {}).get("call_sid"),
        "call_duration_seconds": call_duration,
        "recording_url": (session or {}).get("recording_url"),
        "primary_info": result.disposition,
        "collected_fields": collected_fields,
        "call_overview_summary": summary_text,
        "ai_additional_claim_info": ai_additional_claim_info or None,
        "transcript": result.raw_transcript,
        "formatted_transcript": result.formatted_transcript,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }

    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(None, _publisher.publish_result, result_msg)
    if not ok:
        logger.error("claim_status.publish_result_failed", call_id=call_id)
