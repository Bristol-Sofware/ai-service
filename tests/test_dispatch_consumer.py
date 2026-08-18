"""
AI service — dispatch consumer unit tests.

Tests cover:
  - Session data built correctly from dispatch message
  - Active-call counter incremented on success
  - NACK on malformed JSON
  - NACK on missing call_id
  - NACK when Twilio initiation fails
  - Active-call counter thread safety
"""

import asyncio
import json
import uuid
from unittest.mock import MagicMock, patch, AsyncMock


def _make_dispatch_msg(**overrides):
    msg = {
        "call_id": 391,
        "batch_id": 10,
        "call_code": "C-00391",
        "organization_id": 5,
        "template_id": str(uuid.uuid4()),
        "template_fields": [{"field_id": str(uuid.uuid4()), "field_key": "claim_status"}],
        "patient_name": "John Doe",
        "patient_date_of_birth": "1981-05-29",
        "patient_address": "123 Main St",
        "insurance_name": "BlueCross BlueShield",
        "insurance_phone_number": "+18005551234",
        "patient_primary_insurance_policy_id": "YWY001",
        "provider_name": "Dr. Smith",
        "provider_npi": "1234567890",
        "provider_ptan": "",
        "provider_tax_id": "12-3456789",
        "provider_phone_number": "",
        "provider_practice_name": "Smith Medical",
        "provider_practice_address": "456 Oak Ave",
        "provider_practice_npi": "",
        "provider_callback_number": "",
        "procedure_date": "2026-03-20",
        "claim_billed_amount": "910.99",
    }
    msg.update(overrides)
    return msg


def _make_consumer():
    """
    Build a CallDispatchConsumer with an injected event loop and a mock
    _run_async that executes coroutines synchronously (for unit tests).
    """
    from infrastructure.rabbitmq.consumer import CallDispatchConsumer
    consumer = CallDispatchConsumer.__new__(CallDispatchConsumer)
    consumer._conn = MagicMock()
    consumer._running = True
    consumer._lock = __import__("threading").Lock()

    loop = asyncio.new_event_loop()
    consumer._loop = loop

    # _run_async: run coroutine synchronously in the test's event loop
    def _run_async_sync(coro, timeout=10.0):
        return loop.run_until_complete(coro)

    consumer._run_async = _run_async_sync
    return consumer, loop


class TestCallDispatchConsumer:
    def test_build_session_data_maps_correctly(self):
        consumer, loop = _make_consumer()
        try:
            msg = _make_dispatch_msg()
            session = consumer._build_session_data(msg)

            assert session["current_state"] == "initial"
            assert session["result_status"] == "pending"
            assert session["claim_data"]["patient_name"] == "John Doe"
            assert session["claim_context"] is not None
            assert session["dispatch"]["call_id"] == 391
            assert session["dispatch"]["batch_id"] == 10
            assert session["dispatch"]["template_id"] == msg["template_id"]
            assert len(session["dispatch"]["template_fields"]) == 1
            assert "started_at" in session["dispatch"]
        finally:
            loop.close()

    def test_build_session_data_preserves_real_provider_fields(self):
        """Provider NPI and Tax ID must survive the session build unchanged."""
        consumer, loop = _make_consumer()
        try:
            msg = _make_dispatch_msg(provider_npi="1336221712", provider_tax_id="830322741")
            session = consumer._build_session_data(msg)
            assert session["claim_data"]["provider_npi"] == "1336221712"
            assert session["claim_data"]["provider_tax_id"] == "830322741"
        finally:
            loop.close()

    def test_successful_dispatch_acks_message(self):
        from infrastructure.rabbitmq.consumer import active_calls

        consumer, loop = _make_consumer()
        ch = MagicMock()
        method = MagicMock()
        method.delivery_tag = 1
        method.redelivered = False

        msg = _make_dispatch_msg()

        # Patch store.set / store.update / store.set_sid_index as async no-ops
        mock_store = MagicMock()
        mock_store.set = AsyncMock()
        mock_store.update = AsyncMock()
        mock_store.set_sid_index = AsyncMock()

        try:
            with patch("infrastructure.rabbitmq.consumer.active_calls") as mock_counter:
                mock_counter.value.return_value = 0
                with patch.object(consumer, "_initiate_twilio_call", return_value="CA_test_sid"):
                    with patch("infrastructure.redis.session_store.store", mock_store):
                        consumer._on_message(ch, method, MagicMock(), json.dumps(msg).encode())

            ch.basic_ack.assert_called_once_with(delivery_tag=1)
            ch.basic_nack.assert_not_called()
            mock_store.set.assert_called_once()
            mock_store.set_sid_index.assert_called_once_with("CA_test_sid", "391")
        finally:
            loop.close()

    def test_twilio_failure_nacks_message(self):
        consumer, loop = _make_consumer()
        ch = MagicMock()
        method = MagicMock()
        method.delivery_tag = 2
        method.redelivered = False

        msg = _make_dispatch_msg()

        mock_store = MagicMock()
        mock_store.set = AsyncMock()
        mock_store.update = AsyncMock()
        mock_store.set_sid_index = AsyncMock()

        try:
            with patch("infrastructure.rabbitmq.consumer.active_calls") as mock_counter:
                mock_counter.value.return_value = 0
                with patch.object(consumer, "_initiate_twilio_call", return_value=None):
                    with patch("infrastructure.redis.session_store.store", mock_store):
                        consumer._on_message(ch, method, MagicMock(), json.dumps(msg).encode())

            ch.basic_nack.assert_called_once_with(delivery_tag=2, requeue=False)
            ch.basic_ack.assert_not_called()
        finally:
            loop.close()

    def test_malformed_json_nacks_to_dlq(self):
        consumer, loop = _make_consumer()
        ch = MagicMock()
        method = MagicMock()
        method.delivery_tag = 3

        try:
            consumer._on_message(ch, method, MagicMock(), b"{not valid json")
            ch.basic_nack.assert_called_once_with(delivery_tag=3, requeue=False)
            ch.basic_ack.assert_not_called()
        finally:
            loop.close()

    def test_missing_call_id_nacks_to_dlq(self):
        consumer, loop = _make_consumer()
        ch = MagicMock()
        method = MagicMock()
        method.delivery_tag = 4

        try:
            consumer._on_message(
                ch, method, MagicMock(),
                json.dumps({"batch_id": 10}).encode()
            )
            ch.basic_nack.assert_called_once_with(delivery_tag=4, requeue=False)
        finally:
            loop.close()

    def test_active_call_counter_incremented_on_success(self):
        consumer, loop = _make_consumer()
        ch = MagicMock()
        method = MagicMock()
        method.delivery_tag = 5
        method.redelivered = False

        msg = _make_dispatch_msg()
        mock_store = MagicMock()
        mock_store.set = AsyncMock()
        mock_store.update = AsyncMock()
        mock_store.set_sid_index = AsyncMock()

        try:
            with patch("infrastructure.rabbitmq.consumer.active_calls") as mock_counter:
                mock_counter.value.return_value = 0
                with patch.object(consumer, "_initiate_twilio_call", return_value="CA_xyz"):
                    with patch("infrastructure.redis.session_store.store", mock_store):
                        consumer._on_message(ch, method, MagicMock(), json.dumps(msg).encode())

                mock_counter.increment.assert_called_once()
                ch.basic_ack.assert_called_once()
        finally:
            loop.close()


class TestActiveCallCounter:
    def test_increment_decrement(self):
        from infrastructure.rabbitmq.consumer import _ActiveCallCounter
        c = _ActiveCallCounter()
        assert c.value() == 0
        c.increment()
        c.increment()
        assert c.value() == 2
        c.decrement()
        assert c.value() == 1
        c.decrement()
        c.decrement()  # should not go below 0
        assert c.value() == 0

    def test_thread_safe(self):
        import threading
        from infrastructure.rabbitmq.consumer import _ActiveCallCounter
        c = _ActiveCallCounter()
        threads = [threading.Thread(target=c.increment) for _ in range(100)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert c.value() == 100
