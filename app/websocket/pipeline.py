"""
LLM → TTS → Twilio streaming pipeline.

Sentence-level pipelining: TTS for sentence N starts while LLM is still
generating sentence N+1, reducing latency by 100-300 ms for multi-sentence
responses (e.g. "Thank you. Goodbye." → two TTS requests overlapped with LLM).

Lifecycle of session.speaking:
  - Set True at the start of _stream_voice_response (once per LLM turn)
  - The WebSocket handler sets it False when the IVR starts speaking (interruption)
  - _emit_audio checks it on every 20ms chunk and exits early if False
  - Cleared back to False at the end of _stream_voice_response

Special response detection:
  <DTMF>digits</DTMF>           → DTMF tones, no TTS
  <CLAIM_RESULT>{json}</CLAIM_RESULT> → extract JSON, log, stop
  Plain text                     → sentence-pipeline to TTS → Twilio
"""
import asyncio
import base64
import json
import re
import time
from typing import TYPE_CHECKING

import structlog

from config import settings
from domain.models.session import CallSession
from infrastructure.openai import llm, tts
from prompts.context_builder import LLM_CONTEXT_TURNS
from utils import audio as audio_utils, dtmf as dtmf_utils

if TYPE_CHECKING:
    from fastapi import WebSocket

logger = structlog.get_logger()

_SENT_END_RE = re.compile(r"[.!?](?:\s|$)")
_DTMF_RE = re.compile(r"<DTMF>([\d*#\s]+)</DTMF>", re.IGNORECASE)
_CLAIM_RE = re.compile(r"<CLAIM_RESULT>\s*(\{.*?\}|\[.*?\])\s*</CLAIM_RESULT>", re.DOTALL)
_NOISE_WORDS = frozenset({
    "you", "i", "a", "the", "okay", "ok", "uh", "um", "hmm", "yeah",
    # IVR sentence fragments caught when VAD fires mid-speech
    "please", "thank", "thanks", "sorry", "hold", "moment", "wait",
})
# Matches LLM-generated silence markers: [SILENT], *wait silently*, [silence], etc.
_SILENT_RE = re.compile(r"^\s*(\[SILENT\]|\[silence\]|\*[^*]+\*|\[.*?\])\s*$", re.IGNORECASE)

AUDIO_BLOCK = 6144  # bytes of 24kHz PCM per downsample block (must be divisible by 6)

# 50 ms of 8kHz mu-law silence prepended before TTS audio so the IVR
# can switch from playback → listen mode without triggering a false interrupt.
_SILENCE_50MS_MULAW: bytes = b""  # populated on first import via _init_silence()


def _init_silence() -> None:
    global _SILENCE_50MS_MULAW
    from utils import audio as _audio
    _SILENCE_50MS_MULAW = _audio.pcm16_to_mulaw(b"\x00" * (8000 * 2 * 50 // 1000))


_init_silence()


# ── Public entry point ────────────────────────────────────────────────────────

async def handle_utterance(
    websocket: "WebSocket",
    session: CallSession,
    utterance_pcm_8k: bytes,
    system_prompt: str,
) -> tuple[str, str | None]:
    """
    Full pipeline: STT → LLM → TTS/DTMF.
    Returns (ivr_text, full_llm_reply) or ("", None) if silence/noise.
    """
    from infrastructure.openai import stt

    ivr_text = await stt.transcribe(utterance_pcm_8k)
    if not ivr_text:
        return "", None

    words = ivr_text.split()
    # Strip punctuation before comparing against noise words so "Sorry." and
    # "Sorry?" are caught the same way as "Sorry".
    _normalized = re.sub(r"[^\w]", "", ivr_text).lower()
    if len(words) == 1 and _normalized in _NOISE_WORDS:
        logger.debug("pipeline.noise_filtered", text=ivr_text)
        return "", None

    logger.info("IVR", call_id=session.call_id, text=ivr_text)

    full_reply = await _execute_llm_turn(websocket, session, ivr_text, system_prompt)

    # LLM chose to wait silently — return ivr_text so handler can record it in history
    if full_reply and _SILENT_RE.match(full_reply):
        logger.info("BOT", call_id=session.call_id, action="[SILENT]")
        return ivr_text, full_reply

    # Log what the agent is sending back (text, DTMF, or claim result)
    dtmf_m = _DTMF_RE.search(full_reply)
    claim_m = _CLAIM_RE.search(full_reply)
    if dtmf_m:
        logger.info("BOT", call_id=session.call_id, action="DTMF", digits=dtmf_m.group(1).replace(" ", ""))
    elif claim_m:
        logger.info("BOT", call_id=session.call_id, action="CLAIM_RESULT", data=full_reply[:200])
    else:
        logger.info("BOT", call_id=session.call_id, action="SPEAK", text=full_reply)

    return ivr_text, full_reply


# ── LLM turn execution ────────────────────────────────────────────────────────

async def _execute_llm_turn(
    websocket: "WebSocket",
    session: CallSession,
    user_text: str,
    system_prompt: str,
) -> str:
    """
    Stream LLM output and act on it:
    - Voice text → pipelined TTS streaming
    - <DTMF>…</DTMF> → DTMF tones
    - <CLAIM_RESULT>…</CLAIM_RESULT> → caller handles extraction
    """
    sentence_q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=8)

    async def llm_producer() -> str:
        """Stream LLM tokens; put complete sentences in queue."""
        full_buf = ""
        sent_buf = ""
        special_mode = False

        async for token in llm.stream_tokens(
            session.conversation_history[-LLM_CONTEXT_TURNS:], user_text, system_prompt
        ):
            full_buf += token
            if special_mode:
                continue
            if "<DTMF>" in full_buf or "<CLAIM_RESULT>" in full_buf:
                special_mode = True
                sent_buf = ""
                continue
            sent_buf += token
            while True:
                m = _SENT_END_RE.search(sent_buf)
                if not m:
                    break
                sentence = sent_buf[: m.end()].strip()
                sent_buf = sent_buf[m.end():]
                if sentence and not _SILENT_RE.match(sentence):
                    await sentence_q.put(sentence)

        tail = sent_buf.strip()
        if tail and not special_mode and not _SILENT_RE.match(tail):
            await sentence_q.put(tail)

        await sentence_q.put(None)
        return full_buf

    async def tts_consumer() -> None:
        """Consume sentences sequentially, streaming audio to Twilio."""
        sentences_sent = 0
        while True:
            sentence = await sentence_q.get()
            if sentence is None:
                break
            # If IVR interrupted us between sentences (handler set speaking=False),
            # drain the queue and stop — only after at least one sentence was sent.
            if not session.speaking and sentences_sent > 0:
                while True:
                    try:
                        sentence_q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                return
            await _stream_sentence(websocket, session, sentence)
            sentences_sent += 1

    # session.speaking is managed INSIDE _stream_sentence — set True only when
    # the first real audio frame is about to be emitted (not during LLM latency).
    producer_task = asyncio.create_task(llm_producer())
    try:
        await tts_consumer()
        full_response = await producer_task
    except Exception:
        # Always cancel the producer so the async with client.stream() context
        # closes the HTTP connection back to the pool instead of leaking it.
        # Under batch load, leaked connections exhaust the pool and cause all
        # subsequent calls to time out.
        producer_task.cancel()
        try:
            await producer_task
        except (asyncio.CancelledError, Exception):
            pass
        raise
    finally:
        session.speaking = False

    # Handle special-mode responses (DTMF / CLAIM_RESULT)
    dtmf_match = _DTMF_RE.search(full_response)
    if dtmf_match:
        digits = dtmf_match.group(1).replace(" ", "")
        await _send_dtmf(websocket, session, digits)

    return full_response


# ── Audio streaming helpers ───────────────────────────────────────────────────

async def _stream_sentence(
    websocket: "WebSocket", session: CallSession, text: str
) -> None:
    """
    Stream one sentence through TTS and forward 20ms frames to Twilio.
    session.speaking is set True right before the FIRST audio frame is emitted,
    so the handler only cancels us when real audio is in flight (not during LLM think time).
    """
    # Pre-roll 50ms of silence so the IVR has time to switch from playback
    # → listen mode before the first TTS audio arrives.
    for i in range(0, len(_SILENCE_50MS_MULAW), 160):
        if not await _emit_frame(websocket, session, _SILENCE_50MS_MULAW[i : i + 160]):
            return
        await asyncio.sleep(0.02)

    buf = b""
    _speaking_set = False
    try:
        async for pcm24k in tts.stream_pcm24k(text):
            buf += pcm24k
            if not _speaking_set and len(buf) >= AUDIO_BLOCK:
                # First audio block ready — declare speaking and record timestamp
                # so the handler enforces a cool-off before allowing interrupts.
                session.speaking = True
                session.speaking_since = time.monotonic()
                _speaking_set = True
            while len(buf) >= AUDIO_BLOCK:
                mulaw = audio_utils.pcm24k_to_mulaw8k(buf[:AUDIO_BLOCK])
                buf = buf[AUDIO_BLOCK:]
                for i in range(0, len(mulaw), 160):
                    if not session.speaking:
                        return
                    if not await _emit_frame(websocket, session, mulaw[i : i + 160]):
                        return
                    await asyncio.sleep(0.02)

        # Flush tail (pad to multiple of 6 for the 3:1 downsample)
        if buf and session.speaking:
            pad = (6 - len(buf) % 6) % 6
            mulaw = audio_utils.pcm24k_to_mulaw8k(buf + b"\x00" * pad)
            for i in range(0, len(mulaw), 160):
                if not session.speaking:
                    return
                if not await _emit_frame(websocket, session, mulaw[i : i + 160]):
                    return
                await asyncio.sleep(0.02)

    except Exception as exc:
        logger.error("ws.tts_error", call_id=session.call_id, error=str(exc))

    await _send_mark(websocket, session, "reply_end")


async def _send_dtmf(
    websocket: "WebSocket", session: CallSession, digits: str
) -> None:
    mulaw_bytes = dtmf_utils.generate_mulaw(digits)
    for i in range(0, len(mulaw_bytes), 160):
        if not await _emit_frame(websocket, session, mulaw_bytes[i : i + 160]):
            return
        await asyncio.sleep(0.02)
    await _send_mark(websocket, session, f"dtmf_{digits}")
    logger.info("ws.dtmf_sent", call_id=session.call_id, digits=digits)


# ── Twilio frame I/O ──────────────────────────────────────────────────────────

async def _emit_frame(
    websocket: "WebSocket", session: CallSession, mulaw_chunk: bytes
) -> bool:
    """Send one 20ms mu-law frame to Twilio. Returns False on closed WebSocket."""
    try:
        await websocket.send_text(
            json.dumps({
                "event": "media",
                "streamSid": session.stream_sid,
                "media": {"payload": base64.b64encode(mulaw_chunk).decode("ascii")},
            })
        )
        return True
    except RuntimeError:
        session.speaking = False
        return False


async def _send_mark(
    websocket: "WebSocket", session: CallSession, name: str
) -> None:
    try:
        await websocket.send_text(
            json.dumps({
                "event": "mark",
                "streamSid": session.stream_sid,
                "mark": {"name": name},
            })
        )
    except RuntimeError:
        pass


async def send_clear(websocket: "WebSocket", session: CallSession) -> None:
    """Cancel in-flight audio queued on Twilio's side."""
    try:
        await websocket.send_text(
            json.dumps({"event": "clear", "streamSid": session.stream_sid})
        )
        logger.info("ws.audio_cleared", call_id=session.call_id)
    except RuntimeError:
        pass


# ── Tag extraction helpers ────────────────────────────────────────────────────

def extract_claim_result(llm_response: str) -> tuple[dict | list | None, str]:
    m = _CLAIM_RE.search(llm_response)
    if not m:
        return None, llm_response
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        logger.warning("pipeline.claim_parse_failed", raw=m.group(1)[:200])
        data = {}
    return data, _CLAIM_RE.sub("", llm_response).strip()


def extract_dtmf(llm_response: str) -> tuple[str | None, str]:
    m = _DTMF_RE.search(llm_response)
    if not m:
        return None, llm_response
    digits = m.group(1).replace(" ", "")
    return digits, _DTMF_RE.sub("", llm_response).strip()


def is_silent_reply(reply: str | None) -> bool:
    """True when the LLM emitted a [SILENT] / *wait* marker instead of real output."""
    return bool(reply and _SILENT_RE.match(reply))
