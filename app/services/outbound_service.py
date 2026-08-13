"""
Generic outbound call support plus the OutboundCallService class consumed
by the RabbitMQ CallJobConsumer.

Module-level helpers (store_greeting / pop_greeting / dial) are used by the
REST /calls/outbound endpoint and the WebSocket greeting flow.

OutboundCallService.place_call() is the entry point called by
CallJobConsumer._process_call_job() for every batch call job received from
healthcare-ivr-service-api.  It:
1. Creates a Redis claim-status session (so the WebSocket pipeline can pick
   up the system prompt, patient data, etc.)
2. Initiates the Twilio outbound call.
3. Polls Redis for the session result until the call completes or a timeout
   is reached (default 5 minutes).
4. Returns a result dict that matches CallResultPublisher.publish_result's
   keyword arguments.
"""
import asyncio
import time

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


# ---------------------------------------------------------------------------
# OutboundCallService — used by CallJobConsumer
# ---------------------------------------------------------------------------

_POLL_INTERVAL_S: float = 3.0   # seconds between Redis result polls
_CALL_TIMEOUT_S: float = 300.0  # max wall-clock seconds to wait for a result


class OutboundCallService:
    """
    Orchestrates one outbound IVR call end-to-end.

    place_call() is intentionally synchronous so it can run safely inside the
    pika BlockingConnection consumer thread without requiring a running asyncio
    event loop at the call site.  Async helpers are executed via asyncio.run().
    """

    def place_call(
        self,
        *,
        insurance_phone_number: str,
        patient_name: str,
        patient_date_of_birth: str,
        patient_address: str = "",
        insurance_name: str,
        insurance_phone_number_param: str,
        patient_primary_insurance_policy_id: str,
        provider_name: str,
        provider_npi: str,
        provider_ptan: str = "",
        provider_tax_id: str,
        provider_phone_number: str = "",
        provider_practice_name: str = "",
        provider_practice_address: str = "",
        provider_practice_npi: str = "",
        procedure_date: str,
        claim_billed_amount: str = "",
        provider_callback_number: str = "",
        call_id: str,
        batch_id: int,
    ) -> dict:
        """
        Place an outbound Twilio call, wait for the AI pipeline to finish,
        and return a result dict matching CallResultPublisher.publish_result's
        keyword signature.
        """
        from domain.models.claim import ClaimStatusRequest
        from services import claim_status_service

        req = ClaimStatusRequest(
            call_id=str(call_id),
            patient_name=patient_name,
            patient_date_of_birth=patient_date_of_birth,
            patient_address=patient_address,
            insurance_name=insurance_name,
            insurance_phone_number=insurance_phone_number,
            patient_primary_insurance_policy_id=patient_primary_insurance_policy_id,
            provider_name=provider_name,
            provider_npi=provider_npi,
            provider_ptan=provider_ptan,
            provider_tax_id=provider_tax_id,
            provider_phone_number=provider_phone_number,
            provider_practice_name=provider_practice_name,
            provider_practice_address=provider_practice_address,
            provider_practice_npi=provider_practice_npi,
            procedure_date=procedure_date,
            claim_billed_amount=claim_billed_amount,
            provider_callback_number=provider_callback_number,
        )

        # 1. Create the Redis claim session (async helper → run synchronously).
        call_id_str = asyncio.run(claim_status_service.create_session(req))

        # 2. Initiate the Twilio outbound call.
        twiml_url = f"{settings.PUBLIC_BASE_URL}/twiml/{call_id_str}"
        started_at = time.monotonic()
        try:
            client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            twilio_call = client.calls.create(
                to=insurance_phone_number,
                from_=settings.TWILIO_PHONE_NUMBER,
                url=twiml_url,
                record=True,
                recording_channels="mono",
                recording_status_callback=f"{settings.PUBLIC_BASE_URL}/recordings/callback",
                recording_status_callback_method="POST",
            )
        except Exception as exc:
            logger.error("outbound_service.twilio_error", call_id=call_id_str, error=str(exc))
            return {
                "call_status": "failed",
                "error_message": f"Twilio call initiation failed: {exc}",
            }

        asyncio.run(claim_status_service.update_call_sid(call_id_str, twilio_call.sid))
        logger.info(
            "outbound_service.call_initiated",
            call_id=call_id_str,
            call_sid=twilio_call.sid,
            to=insurance_phone_number,
        )

        # 3. Poll Redis until the session reaches a terminal state or timeout.
        result_data = self._wait_for_result(call_id_str)

        elapsed = int(time.monotonic() - started_at)
        return {
            "call_status": result_data.get("call_status", "failed"),
            "call_duration_seconds": elapsed,
            "provider_call_sid": twilio_call.sid,
            "recording_url": result_data.get("recording_url"),
            "primary_info": result_data.get("primary_info"),
            "call_overview_summary": result_data.get("call_overview_summary"),
            "collected_fields": result_data.get("collected_fields", []),
            "error_message": result_data.get("error_message"),
        }

    def _wait_for_result(self, call_id: str) -> dict:
        """
        Synchronously poll until the call session reports a terminal
        result_status ('complete' or 'failed'), or until _CALL_TIMEOUT_S
        seconds have elapsed.  Uses a plain synchronous Redis connection so
        there is no asyncio loop dependency.
        """
        import json as _json

        deadline = time.monotonic() + _CALL_TIMEOUT_S
        key = f"ivr:session:{call_id}"

        sync_redis = None
        if settings.REDIS_URL:
            try:
                import redis as _redis_sync
                sync_redis = _redis_sync.from_url(
                    settings.REDIS_URL,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=3,
                )
            except Exception as exc:
                logger.warning("outbound_service.sync_redis_unavailable", error=str(exc))

        while time.monotonic() < deadline:
            try:
                if sync_redis:
                    raw = sync_redis.get(key)
                    if raw:
                        session = _json.loads(raw)
                        status = session.get("result_status", "pending")
                        if status in ("complete", "failed"):
                            result = session.get("result") or {}
                            result["call_status"] = (
                                "completed" if status == "complete" else "failed"
                            )
                            if sync_redis:
                                sync_redis.close()
                            return result
                else:
                    # No Redis configured — fall back to the async in-memory store.
                    from infrastructure.redis.session_store import store
                    session = asyncio.run(store.get(call_id))
                    if session:
                        status = session.get("result_status", "pending")
                        if status in ("complete", "failed"):
                            result = session.get("result") or {}
                            result["call_status"] = (
                                "completed" if status == "complete" else "failed"
                            )
                            return result
            except Exception as exc:
                logger.warning("outbound_service.poll_error", call_id=call_id, error=str(exc))

            time.sleep(_POLL_INTERVAL_S)

        if sync_redis:
            try:
                sync_redis.close()
            except Exception:
                pass

        logger.warning("outbound_service.timeout", call_id=call_id)
        return {"call_status": "failed", "error_message": "Call timed out waiting for AI result"}
