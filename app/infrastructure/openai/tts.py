"""
Text-to-Speech via gpt-4o-mini-tts with streaming PCM output.

stream_pcm24k() yields raw 24 kHz 16-bit mono PCM chunks as they arrive.
First chunk typically reaches the caller in 100-200 ms, enabling the
WebSocket handler to begin forwarding audio to Twilio immediately.
"""
from typing import AsyncIterator

import structlog

from config import settings
from infrastructure.openai import get_client

logger = structlog.get_logger()


async def stream_pcm24k(text: str) -> AsyncIterator[bytes]:
    """
    Stream raw 24 kHz PCM from gpt-4o-mini-tts.
    Caller is responsible for downsampling to 8 kHz mu-law for Twilio.
    """
    client = get_client()
    async with client.stream(
        "POST",
        "/v1/audio/speech",
        json={
            "model": settings.TTS_MODEL,
            "input": text,
            "voice": settings.TTS_VOICE,
            "response_format": "pcm",
            "speed": settings.TTS_SPEED,
        },
    ) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes(chunk_size=4096):
            if chunk:
                yield chunk
    logger.debug("tts.stream_complete", chars=len(text))
