"""
LLM — gpt-4o-mini with streaming token output.

stream_tokens() yields individual tokens as they arrive, enabling the
TTS pipeline to start synthesizing before the full response is generated.
get_reply() is a convenience wrapper that accumulates the full response
(used for non-streaming callers).
"""
import json
from typing import AsyncIterator

import structlog

from config import settings
from infrastructure.openai import get_client

logger = structlog.get_logger()


async def stream_tokens(
    conversation_history: list[dict],
    user_text: str,
    system_prompt: str,
) -> AsyncIterator[str]:
    """
    Yield LLM tokens as they stream from gpt-4o-mini.
    First token typically arrives in 80-150 ms.
    """
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(conversation_history)
    messages.append({"role": "user", "content": user_text})

    client = get_client()
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": settings.LLM_MODEL,
            "messages": messages,
            "max_tokens": settings.LLM_MAX_TOKENS,
            "temperature": settings.LLM_TEMPERATURE,
            "stream": True,
        },
    ) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
                token = chunk["choices"][0]["delta"].get("content", "")
                if token:
                    yield token
            except (json.JSONDecodeError, KeyError, IndexError):
                continue


async def get_reply(
    conversation_history: list[dict],
    user_text: str,
    system_prompt: str,
) -> str:
    """Accumulate the full streaming response into a single string."""
    parts: list[str] = []
    async for token in stream_tokens(conversation_history, user_text, system_prompt):
        parts.append(token)
    reply = "".join(parts).strip()
    logger.info("llm.reply", reply=reply[:120])
    return reply
