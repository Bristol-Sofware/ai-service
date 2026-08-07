"""
WebSocket endpoint for Twilio Media Streams.

Twilio message sequence:
  start  → build CallSession, load claim metadata
  media  → VAD accumulation → utterance detection → pipeline
  stop   → close session / mark claim failed
"""
import asyncio
import json
import time

import structlog
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from config import settings
from domain.models.session import CallSession
from utils import audio as audio_utils
from websocket import pipeline
from services import claim_status_service, outbound_service

logger = structlog.get_logger()
router = APIRouter()

_DEFAULT_PROMPT = (
    "You are an AI voice agent on a phone call. "
    "Keep responses short (1-2 sentences), natural to speak aloud."
)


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


# ── VAD ───────────────────────────────────────────────────────────────────────

def _accumulate(session: CallSession, pcm: bytes, chunk_ms: float) -> None:
    session.pcm_buffer.extend(pcm)
    if audio_utils.is_silence(pcm, settings.VAD_SILENCE_THRESHOLD):
        session.silence_ms += chunk_ms
    else:
        session.silence_ms = 0.0


def _has_utterance(session: CallSession) -> bool:
    buffered_ms = len(session.pcm_buffer) / 2 / settings.TWILIO_SAMPLE_RATE * 1000
    return (
        session.silence_ms >= settings.SILENCE_MS_TO_END_UTTERANCE
        and buffered_ms >= settings.MIN_UTTERANCE_MS
    )


def _pop_utterance(session: CallSession) -> bytes:
    audio = bytes(session.pcm_buffer)
    session.pcm_buffer = bytearray()
    session.silence_ms = 0.0
    return audio


# ── Utterance handling ────────────────────────────────────────────────────────

async def _handle_utterance(
    websocket: WebSocket, session: CallSession, utterance_pcm_8k: bytes
) -> None:
    if session.pending_hangup:
        return
    if session._utterance_lock.locked():
        return  # previous turn still in-flight — discard

    async with session._utterance_lock:
        await _process_utterance(websocket, session, utterance_pcm_8k)


async def _process_utterance(
    websocket: WebSocket, session: CallSession, utterance_pcm_8k: bytes
) -> None:
    cs_session = await claim_status_service.get_session(session.call_id)
    system_prompt = cs_session["system_prompt"] if cs_session else _DEFAULT_PROMPT

    # STT → LLM → TTS/DTMF (full pipeline)
    ivr_text, raw_reply = await pipeline.handle_utterance(
        websocket, session, utterance_pcm_8k, system_prompt
    )

    if not ivr_text or raw_reply is None:
        return

    # Update conversation history with what the IVR said
    session.conversation_history.append({"role": "user", "content": ivr_text})

    # Extract claim result if this is a claim-status call
    claim_data: dict | None = None
    after_claim = raw_reply

    if cs_session:
        claim_data, after_claim = pipeline.extract_claim_result(raw_reply)
        if claim_data:
            _reserved = {"call_id", "status", "raw_transcript"}
            claim_fields = {
                k: v
                for k, v in claim_data.items()
                if v is not None and v != "" and k not in _reserved
            }
            if claim_data.get("status"):
                claim_fields["disposition"] = (
                    claim_fields.get("disposition") or claim_data["status"]
                )
            await claim_status_service.complete_session(
                call_id=session.call_id,
                raw_transcript=list(session.conversation_history),
                **claim_fields,
            )
            session.pending_hangup = True
            logger.info(
                "claim_status.result_extracted",
                call_id=session.call_id,
                claim=claim_data,
            )

    # Record what the assistant actually did in the conversation history
    dtmf_digits, speak_text = pipeline.extract_dtmf(after_claim)
    action_record = speak_text or (
        f"<DTMF>{dtmf_digits}</DTMF>" if dtmf_digits else ""
    )
    session.conversation_history.append({"role": "assistant", "content": action_record})

    # Hang up after claim data is confirmed
    if session.pending_hangup and cs_session and cs_session.get("call_sid"):
        asyncio.create_task(
            claim_status_service.hangup(cs_session["call_sid"])
        )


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
        await claim_status_service.fail_session(
            session.call_id, list(session.conversation_history)
        )
        logger.warning("claim_status.ended_without_result", call_id=session.call_id)
