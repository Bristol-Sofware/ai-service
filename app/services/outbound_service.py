"""Generic outbound call (non-claim) support."""
import time
import structlog
from twilio.rest import Client

from config import settings

logger = structlog.get_logger()

# call_id → {"greeting": str, "stored_at": float}
# In-memory is fine for outbound greetings (short-lived, single-process).
_pending: dict[str, dict] = {}
_GREETING_TTL_SECONDS = 300  # 5 minutes; if Twilio never connects, entry is evicted


def _evict_stale() -> None:
    """Remove entries that were never consumed within the TTL."""
    cutoff = time.monotonic() - _GREETING_TTL_SECONDS
    stale = [k for k, v in _pending.items() if v["stored_at"] < cutoff]
    for k in stale:
        logger.warning("outbound.greeting_expired", call_id=k)
        del _pending[k]


def store_greeting(call_id: str, greeting: str) -> None:
    _evict_stale()
    _pending[call_id] = {"greeting": greeting, "stored_at": time.monotonic()}


async def pop_greeting(call_id: str) -> str | None:
    data = _pending.pop(call_id, None)
    return data["greeting"] if data else None


def dial(to: str, twiml_url: str) -> str:
    """Initiate a Twilio call and return the Twilio call SID."""
    client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
    call = client.calls.create(
        to=to,
        from_=settings.TWILIO_PHONE_NUMBER,
        url=twiml_url,
    )
    logger.info("outbound.dialed", to=to, call_sid=call.sid)
    return call.sid


class OutboundCallService:
    """Higher-level outbound call orchestration with status tracking."""

    def place_call(
        self, to: str, greeting: str, call_id: str | None = None
    ) -> dict:
        """Initiate an outbound call; returns a dict with call_status."""
        import uuid as _uuid

        call_id = call_id or str(_uuid.uuid4())
        try:
            store_greeting(call_id, greeting)
            twiml_url = f"{settings.PUBLIC_BASE_URL}/twiml/{call_id}"
            call_sid = dial(to, twiml_url)
            return {"call_id": call_id, "call_sid": call_sid, "call_status": "initiated"}
        except Exception as exc:
            logger.error("outbound.place_call_failed", call_id=call_id, error=str(exc))
            return {"call_id": call_id, "call_sid": None, "call_status": "failed"}

    def _wait_for_result(self, call_id: str, timeout: int = 300) -> dict:
        """Block until a result is available or timeout is reached."""
        import time as _time
        from infrastructure.redis.session_store import store as _store
        import asyncio as _asyncio

        loop = _asyncio.new_event_loop()
        deadline = _time.monotonic() + timeout
        try:
            while _time.monotonic() < deadline:
                session = loop.run_until_complete(_store.get(call_id))
                if session and session.get("result_status") != "pending":
                    return {
                        "call_id": call_id,
                        "call_status": session["result_status"],
                        "result": session.get("result"),
                    }
                _time.sleep(2)
        finally:
            loop.close()
        return {"call_id": call_id, "call_status": "timeout", "result": None}
