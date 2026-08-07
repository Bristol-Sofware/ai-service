"""Generic outbound call (non-claim) support."""
import structlog
from twilio.rest import Client

from config import settings

logger = structlog.get_logger()

# call_id → {"greeting": str}
# In-memory is fine for outbound greetings (short-lived, single-process).
_pending: dict[str, dict] = {}


def store_greeting(call_id: str, greeting: str) -> None:
    _pending[call_id] = {"greeting": greeting}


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
