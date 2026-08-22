"""
CallResultPublisher — publishes call-result messages to the backend.

After the AI service finishes processing a call (completed or failed), it
publishes the structured result to ivr.calls.results so the backend
CallResultConsumer can update Calls, CallAttempt, CallCollectedField, and
CallBatches without any direct DB access from this service.

Thread safety: each publisher owns its own connection. For concurrent publishing
from multiple threads, create one publisher per thread or protect with a lock.
The common pattern here is to call publish_result() from the FastAPI event loop
via asyncio.get_event_loop().run_in_executor(None, publisher.publish_result, data).
"""

import json
import uuid

import pika
import structlog

from infrastructure.rabbitmq.connection import (
    RabbitMQConnection,
    EXCHANGE,
    ROUTING_KEY_RESULTS,
)

logger = structlog.get_logger()


class CallResultPublisher:
    """
    Wraps a single RabbitMQConnection and exposes publish_result().
    Synchronous — designed to run in a thread executor from async callers.
    """

    def __init__(self) -> None:
        self._conn = RabbitMQConnection()

    def connect(self) -> None:
        self._conn.connect()

    def close(self) -> None:
        self._conn.close()

    def publish_result(self, result: dict) -> bool:
        """
        Publish one call-result message.

        Required keys in result:
            call_id          int  — backend Calls.id
            batch_id         int  — backend CallBatches.id
            call_status      str  — one of: completed, failed, no_answer, busy, voicemail, cancelled
            organization_id  int

        Optional but strongly recommended:
            message_id          str  — idempotency key (uuid4)
            call_code           str  — human-readable call code
            provider_call_sid   str  — Twilio call SID
            call_duration_seconds int
            recording_url       str
            primary_info        str  — top-level claim status value
            collected_fields    dict — {field_key: value}
            call_overview_summary str
            transcript          list
            completed_at        str  — ISO-8601

        Returns True on success, False if publish failed.
        """
        message = {
            "message_id": result.get("message_id") or str(uuid.uuid4()),
            "event": "call.result",
            **result,
        }

        body = json.dumps(message, default=str).encode()
        props = pika.BasicProperties(
            delivery_mode=2,  # persistent
            content_type="application/json",
            message_id=message["message_id"],
        )

        _CONN_ERRORS = (
            ConnectionResetError,
            ConnectionError,
            BrokenPipeError,
        )
        try:
            import pika.exceptions as _pika_exc
            _CONN_ERRORS = _CONN_ERRORS + (
                _pika_exc.StreamLostError,
                _pika_exc.AMQPConnectionError,
                _pika_exc.ChannelWrongStateError,
            )
        except Exception:
            pass

        for attempt in range(2):
            try:
                self._conn.channel.basic_publish(
                    exchange=EXCHANGE,
                    routing_key=ROUTING_KEY_RESULTS,
                    body=body,
                    properties=props,
                )
                logger.info(
                    "RESULT_PUBLISHED",
                    call_id=result.get("call_id"),
                    call_code=result.get("call_code"),
                    batch_id=result.get("batch_id"),
                    call_status=result.get("call_status"),
                    message_id=message["message_id"],
                )
                return True
            except _CONN_ERRORS as exc:
                if attempt == 0:
                    logger.warning(
                        "result_publisher.reconnecting",
                        call_id=result.get("call_id"),
                        error=str(exc),
                    )
                    try:
                        self._conn.connect()
                    except Exception as reconn_exc:
                        logger.error(
                            "result_publisher.reconnect_failed",
                            call_id=result.get("call_id"),
                            error=str(reconn_exc),
                        )
                        return False
                else:
                    logger.error(
                        "result_publisher.failed",
                        call_id=result.get("call_id"),
                        error=str(exc),
                    )
                    return False
            except Exception as exc:
                logger.error(
                    "result_publisher.failed",
                    call_id=result.get("call_id"),
                    error=str(exc),
                )
                return False
        return False

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *_):
        self.close()
