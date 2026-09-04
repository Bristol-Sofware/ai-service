"""
Session store with Redis primary and in-memory fallback.

All active call sessions (claim data, system prompt, result, call_sid)
are stored here with a TTL so abandoned calls auto-expire.

PHI note: session data contains patient information (PHI). Redis must be
configured with auth and TLS in production. Set REDIS_URL accordingly.
"""
import json
from typing import Any

import structlog

logger = structlog.get_logger()

_KEY_PREFIX = "ivr:session:"


class SessionStore:
    def __init__(self) -> None:
        self._redis: Any = None
        self._memory: dict[str, dict] = {}
        self._ttl: int = 3600

    async def startup(self, redis_url: str, ttl: int = 3600) -> None:
        self._ttl = ttl
        if not redis_url:
            logger.info("session_store.in_memory", reason="REDIS_URL not set")
            return
        try:
            import redis.asyncio as aioredis  # type: ignore[import]
            self._redis = await aioredis.from_url(
                redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=3,
            )
            await self._redis.ping()
            logger.info("session_store.redis_connected", url=redis_url)
        except Exception as exc:
            logger.warning("session_store.redis_unavailable", error=str(exc))
            self._redis = None

    async def shutdown(self) -> None:
        if self._redis:
            await self._redis.aclose()

    async def get(self, call_id: str) -> dict | None:
        key = _KEY_PREFIX + call_id
        if self._redis:
            raw = await self._redis.get(key)
            return json.loads(raw) if raw else None
        return self._memory.get(call_id)

    async def set(self, call_id: str, data: dict) -> None:
        if self._redis:
            await self._redis.setex(_KEY_PREFIX + call_id, self._ttl, json.dumps(data, default=str))
        else:
            self._memory[call_id] = data

    async def update(self, call_id: str, patch: dict) -> None:
        existing = await self.get(call_id) or {}
        existing.update(patch)
        await self.set(call_id, existing)

    async def delete(self, call_id: str) -> None:
        if self._redis:
            await self._redis.delete(_KEY_PREFIX + call_id)
        else:
            self._memory.pop(call_id, None)

    # ── SID reverse-index ─────────────────────────────────────────────────
    # call_sid → call_id, used by the recording webhook to find the session.

    async def set_sid_index(self, call_sid: str, call_id: str) -> None:
        key = "ivr:sid:" + call_sid
        if self._redis:
            await self._redis.setex(key, self._ttl, call_id)
        else:
            self._memory["__sid__" + call_sid] = call_id

    async def get_sid_index(self, call_sid: str) -> str | None:
        key = "ivr:sid:" + call_sid
        if self._redis:
            return await self._redis.get(key)
        return self._memory.get("__sid__" + call_sid)

    # ── Long-lived download indexes (7-day TTL) ───────────────────────────
    # These survive well beyond the main session TTL so recordings and
    # transcripts remain downloadable from the frontend hours/days after a call.

    _DOWNLOAD_TTL = 86_400 * 7  # 7 days

    async def set_recording_index(self, call_id: str, call_sid: str) -> None:
        """Persist call_id → call_sid mapping for recording downloads."""
        key = "ivr:rec:" + call_id
        if self._redis:
            await self._redis.setex(key, self._DOWNLOAD_TTL, call_sid)
        else:
            self._memory["__rec__" + call_id] = call_sid

    async def get_recording_index(self, call_id: str) -> str | None:
        key = "ivr:rec:" + call_id
        if self._redis:
            return await self._redis.get(key)
        return self._memory.get("__rec__" + call_id)

    async def set_transcript(self, call_id: str, transcript: str) -> None:
        """Persist the formatted transcript for download after session expiry."""
        key = "ivr:transcript:" + call_id
        if self._redis:
            await self._redis.setex(key, self._DOWNLOAD_TTL, transcript)
        else:
            self._memory["__transcript__" + call_id] = transcript

    async def get_transcript(self, call_id: str) -> str | None:
        key = "ivr:transcript:" + call_id
        if self._redis:
            return await self._redis.get(key)
        return self._memory.get("__transcript__" + call_id)


# Module-level singleton — shared across all requests in one process.
store = SessionStore()
