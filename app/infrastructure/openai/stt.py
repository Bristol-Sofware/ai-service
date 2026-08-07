"""
Speech-to-Text via gpt-4o-mini-transcribe.

Sends raw 8 kHz 16-bit PCM as a WAV to /v1/audio/transcriptions.
Fully async — no thread pool needed.
Latency target: < 200 ms for typical IVR utterances.
"""
import uuid as _uuid

import structlog

from config import settings
from utils.audio import pcm8k_to_wav
from infrastructure.openai import get_client

logger = structlog.get_logger()


async def transcribe(pcm_8k: bytes) -> str:
    """
    Transcribe 8 kHz 16-bit mono PCM.
    Returns the transcribed text, empty string if no speech detected.
    """
    wav_bytes = pcm8k_to_wav(pcm_8k)
    boundary = _uuid.uuid4().hex

    body = _build_multipart(wav_bytes, boundary)
    content_type = f"multipart/form-data; boundary={boundary}"

    client = get_client()
    response = await client.post(
        "/v1/audio/transcriptions",
        content=body,
        headers={"Content-Type": content_type},
    )
    response.raise_for_status()
    text = response.json().get("text", "").strip()
    logger.debug("stt.transcribed", chars=len(text), text=text[:80])
    return text


def _field(name: str, value: str, boundary: str) -> bytes:
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n"
    ).encode()


def _build_multipart(wav_bytes: bytes, boundary: str) -> bytes:
    parts = [
        _field("model", settings.STT_MODEL, boundary),
        _field("language", settings.WHISPER_LANGUAGE, boundary),
        _field("response_format", "json", boundary),
        # File field
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode(),
        wav_bytes,
        b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(parts)
