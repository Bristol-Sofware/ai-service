"""
CallResultPublisher — publishes call-result messages back to healthcare-ivr-service-api.

Called by the CallJobConsumer after a Twilio call completes (or fails).
The healthcare-ivr-service-api's CallResultConsumer reads these messages
and updates the Calls / CallBatches DB tables.
"""

import json
import uuid
from datetime import datetime, timezone

import pika
import structlog

from infrastructure.rabbitmq.connection import (
    RabbitMQConnection,
    EXCHANGE,
    ROUTING_KEY_RESULTS,
)

logger = structlog.get_logger()


class CallResultPublisher:
    """Publishes call-result messages to ivr.calls.results."""

    def __init__(self) -> None:
        self._conn = RabbitMQConnection()

    def connect(self) -> None:
        self._conn.connect()

    def close(self) -> None:
        self._conn.close()

    def publish_result(
        self,
        *,
        call_id: int,
        call_code: str,
        batch_id: int,
        call_status: str,
        call_duration_seconds: int | None = None,
        provider_call_sid: str | None = None,
        recording_url: str | None = None,
        primary_info: str | None = None,
        call_overview_summary: str | None = None,
        collected_fields: list[dict] | None = None,
        error_message: str | None = None,
    ) -> bool:
        """
        Publish a call-result message.

        Parameters
        ----------
        call_status : str
            One of: completed, failed, no_answer, busy, voicemail, cancelled
        collected_fields : list[dict]
            Each dict: {"field_key": str, "value": str}
        """
        message = {
            "message_id":            str(uuid.uuid4()),
            "event":                 "call.result",
            "call_id":               call_id,
            "call_code":             call_code,
            "batch_id":              batch_id,
            "call_status":           call_status,
            "call_duration_seconds": call_duration_seconds,
            "provider_call_sid":     provider_call_sid,
            "recording_url":         recording_url,
            "primary_info":          primary_info,
            "call_overview_summary": call_overview_summary,
            "collected_fields":      collected_fields or [],
            "error_message":         error_message,
            "completed_at":          datetime.now(timezone.utc).isoformat(),
        }

        body  = json.dumps(message).encode()
        props = pika.BasicProperties(
            delivery_mode=2,
            content_type="application/json",
            message_id=message["message_id"],
        )

        try:
            self._conn.channel.basic_publish(
                exchange=EXCHANGE,
                routing_key=ROUTING_KEY_RESULTS,
                body=body,
                properties=props,
            )
            logger.info("rabbitmq.result_published", call_id=call_id, status=call_status)
            return True
        except Exception as exc:
            logger.error("rabbitmq.publish_result_failed", call_id=call_id, error=str(exc))
            return False

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *_):
        self.close()
