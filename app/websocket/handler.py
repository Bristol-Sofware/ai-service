"""
WebSocket endpoint for Twilio Media Streams.

Twilio message sequence:
  start  → build CallSession, load claim context once from Redis
  media  → VAD accumulation → utterance detection → pipeline
  stop   → close session / mark claim failed
"""
import asyncio
import json
import re
import time

import structlog
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from config import settings
from domain.models.session import CallSession
from prompts.context_builder import LLM_CONTEXT_TURNS, build_system_prompt, infer_next_state, update_state
from utils import audio as audio_utils
from websocket import pipeline
from websocket.pipeline import is_silent_reply
from services import claim_status_service, outbound_service

logger = structlog.get_logger()
router = APIRouter()

_DEFAULT_PROMPT = (
    "You are an AI voice agent on a phone call. "
    "Keep responses short (1-2 sentences), natural to speak aloud."
)

# Maximum PCM buffer before force-flushing (~30s at 8kHz prevents unbounded accumulation)
_MAX_UTTERANCE_MS = 30_000


@router.websocket("/ws/media-stream/{call_id}")
async def media_stream(websocket: WebSocket, call_id: str) -> None:
    await websocket.accept()
    session: CallSession | None = None
    logger.info("ws.connected", call_id=call_id)

    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            event = msg.get("event")

            # ── stream start ──────────────────────────────────────────────────
            if event == "start":
                start = msg["start"]
                session = CallSession(
                    call_id=call_id,
                    call_sid=start.get("callSid", call_id),
                    stream_sid=start.get("streamSid", ""),
                )
                logger.info("ws.stream_started", call_sid=session.call_sid, call_id=call_id)

                # Load claim context once — no Redis GET needed per utterance
                await _load_claim_context(session)

                # Generic outbound call: speak the stored greeting immediately
                greeting = await outbound_service.pop_greeting(call_id)
                if greeting:
                    asyncio.create_task(_speak_greeting(websocket, session, greeting))

                # Claim-status calls: IVR speaks first — we listen

            # ── inbound audio ─────────────────────────────────────────────────
            elif event == "media" and session is not None:
                mulaw = audio_utils.decode_twilio_chunk(msg["media"]["payload"])
                pcm = audio_utils.mulaw_to_pcm16(mulaw)
                chunk_ms = len(pcm) / 2 / settings.TWILIO_SAMPLE_RATE * 1000

                # IVR speaks while we're streaming → cancel our audio.
                # Two guards prevent false cancellation:
                #   1. Higher RMS threshold (ignores side-tones / beeps)
                #   2. 3-second cool-off so IVR acknowledgment sounds don't
                #      cancel our TTS right after we start speaking.
                _speaking_long_enough = (
                    time.monotonic() - session.speaking_since
                ) > 3.0
                if (
                    session.speaking
                    and _speaking_long_enough
                    and not audio_utils.is_silence(pcm, settings.SPEECH_INTERRUPT_THRESHOLD)
                ):
                    session.speaking = False
                    asyncio.create_task(pipeline.send_clear(websocket, session))

                _accumulate(session, pcm, chunk_ms)

                if _has_utterance(session):
                    utterance = _pop_utterance(session)
                    asyncio.create_task(_handle_utterance(websocket, session, utterance))

            # ── stream stop ───────────────────────────────────────────────────
            elif event == "stop":
                logger.info("ws.stream_stopped", call_id=call_id)
                break

    except WebSocketDisconnect:
        logger.info("ws.disconnected", call_id=call_id)
    finally:
        if session:
            await _finalize(session)


# ── Multi-claim detection ────────────────────────────────────────────────────

_MULTI_CLAIM_RE = re.compile(r"\bfound\s+(\w+)\s+claims?\b", re.IGNORECASE)
_WORD_TO_NUM: dict[str, int] = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}


def _detect_claim_count(session: CallSession, ivr_text: str) -> None:
    """Set session.expected_claim_count when IVR announces multiple claims found."""
    m = _MULTI_CLAIM_RE.search(ivr_text)
    if not m:
        return
    word = m.group(1).lower()
    count = _WORD_TO_NUM.get(word) or (int(word) if word.isdigit() else 0)
    if count > 1:
        session.expected_claim_count = count
        logger.info(
            "claim_status.multi_claim_detected",
            call_id=session.call_id,
            expected=count,
        )


# ── Claim context loader (called once per call at stream start) ───────────────

async def _load_claim_context(session: CallSession) -> None:
    """Load structured claim context and persisted state from Redis into session."""
    cs_session = await claim_status_service.get_session(session.call_id)
    if not cs_session:
        logger.info("ws.no_redis_session", call_id=session.call_id)
        return
    claim_ctx_data = cs_session.get("claim_context")
    if claim_ctx_data:
        try:
            from domain.models.claim_context import ClaimContext
            session.claim_context = ClaimContext.model_validate(claim_ctx_data)
        except Exception as exc:
            logger.error(
                "ws.claim_context_invalid",
                call_id=session.call_id,
                error=str(exc),
            )
    dispatch = cs_session.get("dispatch") or {}
    session.template_fields = dispatch.get("template_fields") or []
    current_state_val = cs_session.get("current_state")
    if current_state_val:
        from domain.models.claim_context import IVRState
        try:
            session.ivr_state = IVRState(current_state_val)
        except ValueError:
            pass
    logger.info(
        "ws.claim_context_loaded",
        call_id=session.call_id,
        has_context=session.claim_context is not None,
        state=session.ivr_state.value,
    )
    if session.claim_context is not None:
        ctx = session.claim_context
        logger.info(
            "CALL_START",
            call_id=session.call_id,
            patient=ctx.patient.name,
            insurance=ctx.insurance.name,
            dob=ctx.patient.date_of_birth,
            dos=ctx.claim.date_of_service,
            policy_id=ctx.insurance.policy_id,
        )
    elif cs_session.get("dispatch"):
        # Dispatch call with no claim context — the AI has no patient/provider
        # data to work with. Fail immediately rather than wasting a live IVR
        # call that would produce no useful output.
        logger.error(
            "ws.claim_context_missing_for_dispatch_call",
            call_id=session.call_id,
        )
        await claim_status_service.fail_session(session.call_id, [])
        await claim_status_service.hangup(session.call_sid)
        session.pending_hangup = True


# ── VAD ───────────────────────────────────────────────────────────────────────

def _accumulate(session: CallSession, pcm: bytes, chunk_ms: float) -> None:
    # Discard inbound audio while TTS is playing to suppress echo accumulation
    if session.speaking:
        return
    session.pcm_buffer.extend(pcm)
    if audio_utils.is_silence(pcm, settings.VAD_SILENCE_THRESHOLD):
        session.silence_ms += chunk_ms
    else:
        session.silence_ms = 0.0


def _has_utterance(session: CallSession) -> bool:
    buffered_ms = len(session.pcm_buffer) / 2 / settings.TWILIO_SAMPLE_RATE * 1000
    if buffered_ms >= _MAX_UTTERANCE_MS:
        return True  # force-flush to prevent unbounded buffer growth
    return (
        session.silence_ms >= settings.SILENCE_MS_TO_END_UTTERANCE
        and buffered_ms >= settings.MIN_UTTERANCE_MS
    )


def _pop_utterance(session: CallSession) -> bytes:
    audio = bytes(session.pcm_buffer)
    session.pcm_buffer = bytearray()
    silence_ms = session.silence_ms
    session.silence_ms = 0.0
    return audio_utils.trim_trailing_silence(audio, silence_ms)


# ── Utterance handling ────────────────────────────────────────────────────────

async def _handle_utterance(
    websocket: WebSocket, session: CallSession, utterance_pcm_8k: bytes
) -> None:
    if session.pending_hangup:
        return
    if session._utterance_lock.locked():
        return  # previous turn still in-flight — discard

    async with session._utterance_lock:
        try:
            await _process_utterance(websocket, session, utterance_pcm_8k)
        except Exception as exc:
            # Log and absorb — losing one IVR turn is recoverable but an
            # unhandled exception here would kill the asyncio task silently
            # (the create_task caller never sees it) and leave the call stuck.
            logger.error(
                "ws.utterance_failed",
                call_id=session.call_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )


async def _process_utterance(
    websocket: WebSocket, session: CallSession, utterance_pcm_8k: bytes
) -> None:
    # Build prompt locally — zero Redis calls on the hot path
    system_prompt = build_system_prompt(session)

    if session.claim_context is None:
        # Retry loading context in case the Redis write was slow at call start.
        try:
            await _load_claim_context(session)
            if session.claim_context is not None:
                system_prompt = build_system_prompt(session)
        except Exception:
            pass

    logger.info(
        "LLM_CONTEXT",
        call_id=session.call_id,
        state=session.ivr_state.value,
        history_turns=min(len(session.conversation_history), LLM_CONTEXT_TURNS),
        claim_context_loaded=session.claim_context is not None,
    )

    # STT → LLM → TTS/DTMF (full pipeline)
    ivr_text, raw_reply = await pipeline.handle_utterance(
        websocket, session, utterance_pcm_8k, system_prompt
    )

    if not ivr_text or raw_reply is None:
        return

    # ── [SILENT] path ─────────────────────────────────────────────────────────
    # Record the IVR utterance + silent response in history so the LLM retains
    # context across turns (e.g. "I found four claims" → detect count here).
    if is_silent_reply(raw_reply):
        session.conversation_history.append({"role": "user", "content": ivr_text})
        session.conversation_history.append({"role": "assistant", "content": "[SILENT]"})
        _detect_claim_count(session, ivr_text)
        return

    # Advance IVR state based on what the IVR just said
    next_state = infer_next_state(ivr_text, session.ivr_state)
    state_changed = update_state(session, next_state)

    # Append IVR turn to full transcript
    session.conversation_history.append({"role": "user", "content": ivr_text})

    # Extract claim result if this is a claim-status call
    claim_data: dict | list | None = None
    after_claim = raw_reply

    if session.claim_context is not None:
        claim_data, after_claim = pipeline.extract_claim_result(raw_reply)

        # Recovery: state machine detected a claim result but LLM didn't emit the tag
        # (e.g. LLM responded to an embedded fax/repeat offer instead of extracting).
        # Only fire when the state JUST transitioned to claim_result (state_changed=True).
        # Without this guard, navigation prompts in multi-claim sessions (e.g. "would you
        # like line details?") would spuriously trigger recovery while state stays CLAIM_RESULT.
        if claim_data is None and next_state.value == "claim_result" and state_changed:
            logger.warning(
                "claim_status.recovery_attempt",
                call_id=session.call_id,
                ivr_text=ivr_text[:120],
            )
            recovery_reply = await pipeline._execute_llm_turn(
                websocket, session, ivr_text, system_prompt
            )
            claim_data, after_claim = pipeline.extract_claim_result(recovery_reply)
            if claim_data:
                raw_reply = recovery_reply
            else:
                # Recovery exhausted — force not_found so the call ends with a
                # meaningful status instead of drifting until Twilio disconnects
                # and _finalize() records a generic "failed".
                logger.warning(
                    "claim_status.recovery_exhausted_forcing_not_found",
                    call_id=session.call_id,
                )
                claim_data = {"status": "not_found"}
                after_claim = ""

        if claim_data is not None:
            await _handle_claim_data(websocket, session, ivr_text, raw_reply, claim_data)
            return

    # Persist state to Redis only when it changed (fire-and-forget)
    if state_changed:
        asyncio.create_task(
            claim_status_service.update_ivr_state(session.call_id, session.ivr_state)
        )

    # Record assistant action in transcript
    dtmf_digits, speak_text = pipeline.extract_dtmf(after_claim)
    action_record = speak_text or (
        f"<DTMF>{dtmf_digits}</DTMF>" if dtmf_digits else ""
    )
    session.conversation_history.append({"role": "assistant", "content": action_record})


async def _handle_claim_data(
    websocket: WebSocket,
    session: CallSession,
    ivr_text: str,
    raw_reply: str,
    claim_data: dict | list,
) -> None:
    """Accumulate claim(s) and complete the session when all expected claims are collected."""
    from domain.models.claim_context import IVRState

    # Normalise: LLM may return a single dict or an array of dicts.
    new_claims: list[dict] = claim_data if isinstance(claim_data, list) else [claim_data]

    session.collected_claims.extend(new_claims)

    logger.info(
        "claim_status.result_extracted",
        call_id=session.call_id,
        claim=claim_data,
        collected=len(session.collected_claims),
        expected=session.expected_claim_count,
    )

    # Record this turn in history so later turns see what was captured.
    session.conversation_history.append({"role": "assistant", "content": raw_reply})

    all_collected = (
        session.expected_claim_count < 2
        or len(session.collected_claims) >= session.expected_claim_count
    )

    if not all_collected:
        # More claims are coming — stay on the line.
        logger.info(
            "claim_status.awaiting_more_claims",
            call_id=session.call_id,
            collected=len(session.collected_claims),
            expected=session.expected_claim_count,
        )
        return

    # ── All claims collected (or single-claim path) ───────────────────────────
    if session.expected_claim_count > 1:
        # Multi-claim: pass the full list; derive disposition from first claim.
        first = session.collected_claims[0]
        disposition = first.get("disposition") or first.get("status")
        claim_fields: dict = {
            "claims": session.collected_claims,
            "disposition": disposition,
        }
    else:
        # Single-claim path — preserve original field-level detail.
        single = session.collected_claims[0]
        _reserved = {"call_id", "status", "raw_transcript"}
        claim_fields = {
            k: v
            for k, v in single.items()
            if v is not None and v != "" and k not in _reserved
        }
        if single.get("status"):
            claim_fields["disposition"] = claim_fields.get("disposition") or single["status"]

    await claim_status_service.complete_session(
        call_id=session.call_id,
        raw_transcript=list(session.conversation_history),
        **claim_fields,
    )
    session.pending_hangup = True
    update_state(session, IVRState.COMPLETE)
    asyncio.create_task(
        claim_status_service.update_ivr_state(session.call_id, session.ivr_state)
    )
    await claim_status_service.hangup(session.call_sid)


# ── Greeting for generic outbound calls ──────────────────────────────────────

async def _speak_greeting(
    websocket: WebSocket, session: CallSession, greeting: str
) -> None:
    """Speak a stored greeting on call connect (no LLM involved)."""
    await pipeline._stream_sentence(websocket, session, greeting)
    session.speaking = False


# ── Finalize ─────────────────────────────────────────────────────────────────

async def _finalize(session: CallSession) -> None:
    cs_session = await claim_status_service.get_session(session.call_id)
    if cs_session and cs_session.get("result_status") == "pending":
        if session.collected_claims:
            # Call ended mid-collection — save whatever claims were gathered.
            first = session.collected_claims[0]
            disposition = first.get("disposition") or first.get("status")
            claim_fields: dict = {"disposition": disposition}
            if len(session.collected_claims) > 1:
                claim_fields["claims"] = session.collected_claims
            else:
                single = session.collected_claims[0]
                _reserved = {"call_id", "status", "raw_transcript"}
                claim_fields.update({
                    k: v for k, v in single.items()
                    if v is not None and v != "" and k not in _reserved
                })
            await claim_status_service.complete_session(
                call_id=session.call_id,
                raw_transcript=list(session.conversation_history),
                **claim_fields,
            )
            logger.warning(
                "claim_status.partial_claims_on_hangup",
                call_id=session.call_id,
                collected=len(session.collected_claims),
                expected=session.expected_claim_count,
            )
        else:
            await claim_status_service.fail_session(
                session.call_id, list(session.conversation_history)
            )
            logger.warning("claim_status.ended_without_result", call_id=session.call_id)
    # Decrement the concurrency counter. For REST-initiated calls this is a
    # no-op (counter stays 0), which is safe since decrement() never goes below 0.
    from infrastructure.rabbitmq.consumer import active_calls
    active_calls.decrement()
