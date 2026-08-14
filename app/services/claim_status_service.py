"""
Claim-status business logic.

Wraps the session store (Redis / in-memory) so the WebSocket handler
and REST API both read/write through one consistent interface.

Redis layout per call_id:
  claim_data    — original request fields (for audit / replay)
  claim_context — structured ClaimContext dict (loaded once into CallSession)
  current_state — IVRState.value string (synced from CallSession after each turn)
  call_sid      — Twilio call SID (set after dial)
  result_status — "pending" | "complete" | "failed"
  result        — ClaimStatusResult dict (set on complete/fail)
"""
import asyncio
import uuid
from typing import Any

import structlog
from twilio.rest import Client

from config import settings
from domain.models.claim import ClaimStatusRequest, ClaimStatusResult
from infrastructure.redis.session_store import store

logger = structlog.get_logger()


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
        **claim_fields,
    )
    await store.update(
        call_id,
        {"result_status": "complete", "result": result.model_dump()},
    )
    logger.info("claim_status.completed", call_id=call_id, result=result.model_dump())


async def fail_session(call_id: str, raw_transcript: list[dict]) -> None:
    result = ClaimStatusResult(
        call_id=call_id,
        status="failed",
        raw_transcript=raw_transcript,
    )
    await store.update(
        call_id,
        {"result_status": "failed", "result": result.model_dump()},
    )


async def get_result(call_id: str) -> dict | None:
    session = await store.get(call_id)
    if not session:
        return None
    return session.get("result") or {"call_id": call_id, "status": session["result_status"]}


async def hangup(call_sid: str) -> None:
    """Hang up the Twilio call — runs in default executor to avoid blocking."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _hangup_sync, call_sid)


def _hangup_sync(call_sid: str) -> None:
    try:
        Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN).calls(
            call_sid
        ).update(status="completed")
        logger.info("claim_status.hung_up", call_sid=call_sid)
    except Exception as exc:
        logger.error("claim_status.hangup_failed", call_sid=call_sid, error=str(exc))
