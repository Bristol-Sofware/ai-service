"""
RabbitMQ connection for the AI service.

Declares the canonical topology — same exchange/queue names as the backend so
both services agree on where messages live without any coordination:

  ivr.exchange (direct, durable)
    ├── ivr.calls.dispatch   routing_key=call.dispatch  (backend→AI)
    └── ivr.calls.results    routing_key=call.results   (AI→backend)

  ivr.dlx (direct, durable)  — dead-letter exchange
    ├── ivr.calls.dispatch.dlq
    └── ivr.calls.results.dlq
"""

import time
import threading

import pika
import structlog

from config import settings

logger = structlog.get_logger()

# ── Topology constants (must match backend) ────────────────────────────────────
EXCHANGE = "ivr.exchange"
DLX = "ivr.dlx"

QUEUE_DISPATCH = "ivr.calls.dispatch"
QUEUE_RESULTS = "ivr.calls.results"
QUEUE_DISPATCH_DLQ = "ivr.calls.dispatch.dlq"
QUEUE_RESULTS_DLQ = "ivr.calls.results.dlq"

ROUTING_KEY_DISPATCH = "call.dispatch"
ROUTING_KEY_RESULTS = "call.results"


def _credentials() -> pika.PlainCredentials:
    return pika.PlainCredentials(settings.RABBITMQ_USERNAME, settings.RABBITMQ_PASSWORD)


def create_connection() -> pika.BlockingConnection:
    """Open a new BlockingConnection. Caller owns the lifecycle."""
    params = pika.ConnectionParameters(
        host=settings.RABBITMQ_HOST,
        port=settings.RABBITMQ_PORT,
        virtual_host=settings.RABBITMQ_VHOST,
        credentials=_credentials(),
        heartbeat=600,
        blocked_connection_timeout=300,
    )
    return pika.BlockingConnection(params)


def declare_topology(channel: pika.adapters.blocking_connection.BlockingChannel) -> None:
    """
    Idempotently declare all exchanges and queues.
    Safe to call on every connection/reconnect — RabbitMQ ignores redeclaration
    of existing resources with the same parameters.
    """
    # Dead-letter exchange
    channel.exchange_declare(exchange=DLX, exchange_type="direct", durable=True)
    channel.queue_declare(queue=QUEUE_DISPATCH_DLQ, durable=True)
    channel.queue_declare(queue=QUEUE_RESULTS_DLQ, durable=True)
    channel.queue_bind(exchange=DLX, queue=QUEUE_DISPATCH_DLQ, routing_key=ROUTING_KEY_DISPATCH)
    channel.queue_bind(exchange=DLX, queue=QUEUE_RESULTS_DLQ, routing_key=ROUTING_KEY_RESULTS)

    # Main exchange
    channel.exchange_declare(exchange=EXCHANGE, exchange_type="direct", durable=True)

    dlx_args = {"x-dead-letter-exchange": DLX}
    channel.queue_declare(
        queue=QUEUE_DISPATCH,
        durable=True,
        arguments={**dlx_args, "x-dead-letter-routing-key": ROUTING_KEY_DISPATCH},
    )
    channel.queue_declare(
        queue=QUEUE_RESULTS,
        durable=True,
        arguments={**dlx_args, "x-dead-letter-routing-key": ROUTING_KEY_RESULTS},
    )
    channel.queue_bind(exchange=EXCHANGE, queue=QUEUE_DISPATCH, routing_key=ROUTING_KEY_DISPATCH)
    channel.queue_bind(exchange=EXCHANGE, queue=QUEUE_RESULTS, routing_key=ROUTING_KEY_RESULTS)

    logger.info("rabbitmq.topology_declared")


class RabbitMQConnection:
    """
    Thread-safe wrapper around a single BlockingConnection + channel.
    Reconnects automatically on AMQP errors with exponential back-off.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connection: pika.BlockingConnection | None = None
        self._channel: pika.adapters.blocking_connection.BlockingChannel | None = None

    @property
    def channel(self) -> pika.adapters.blocking_connection.BlockingChannel:
        with self._lock:
            if not self._is_open():
                self._reconnect()
            return self._channel

    def connect(self) -> None:
        with self._lock:
            self._reconnect()

    def close(self) -> None:
        with self._lock:
            try:
                if self._channel and self._channel.is_open:
                    self._channel.close()
                if self._connection and self._connection.is_open:
                    self._connection.close()
            except Exception as exc:
                logger.warning("rabbitmq.close_error", error=str(exc))
            finally:
                self._channel = None
                self._connection = None

    def _is_open(self) -> bool:
        return (
            self._connection is not None
            and self._connection.is_open
            and self._channel is not None
            and self._channel.is_open
        )

    def _reconnect(self, retries: int = 5, delay: float = 5.0) -> None:
        for attempt in range(1, retries + 1):
            try:
                self._connection = create_connection()
                self._channel = self._connection.channel()
                self._channel.basic_qos(prefetch_count=settings.RABBITMQ_PREFETCH)
                declare_topology(self._channel)
                logger.info("rabbitmq.connected", attempt=attempt)
                return
            except Exception as exc:
                logger.error("rabbitmq.connect_failed", attempt=attempt, total=retries, error=str(exc))
                if attempt < retries:
                    time.sleep(delay)
        raise RuntimeError("RabbitMQ: exhausted connection retries")
