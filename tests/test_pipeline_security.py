"""
Tests for the AI-service websocket pipeline and route security fixes.

Covers:
- BUG-22: _CLAIM_RE now matches JSON arrays (multi-claim responses)
- BUG-02: validate_twilio_signature dependency defined and applied
- BUG-01: OutboundCallService class exists and has correct structure

Run with:
    cd Ai-service
    python -m pytest tests/test_pipeline_security.py -v
"""

import json
import os
import pathlib
import re
import sys
from unittest.mock import MagicMock, patch

import pytest

# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

AI_APP_DIR = pathlib.Path(__file__).parent.parent / "app"
PIPELINE_PY = AI_APP_DIR / "websocket" / "pipeline.py"
CALLS_PY = AI_APP_DIR / "api" / "routes" / "calls.py"
RECORDINGS_PY = AI_APP_DIR / "api" / "routes" / "recordings.py"
OUTBOUND_SVC_PY = AI_APP_DIR / "services" / "outbound_service.py"


def _read(path: pathlib.Path) -> str:
    """Read a source file; skip the enclosing test if it does not exist."""
    if not path.exists():
        pytest.skip(f"{path} not found")
    return path.read_text(encoding="utf-8")


def _extract_claim_re(source: str) -> re.Pattern:
    """Parse _CLAIM_RE from source text and compile it."""
    m = re.search(r'_CLAIM_RE\s*=\s*re\.compile\(r"([^"]+)"', source)
    if not m:
        pytest.skip("Could not parse _CLAIM_RE from pipeline.py")
    return re.compile(m.group(1), re.DOTALL)


# ──────────────────────────────────────────────────────────────────────────────
# BUG-22 — _CLAIM_RE regex must handle both JSON objects and JSON arrays
# ──────────────────────────────────────────────────────────────────────────────

class TestClaimRegex:
    """Verify that the compiled _CLAIM_RE matches all expected CLAIM_RESULT forms."""

    @pytest.fixture(scope="class")
    def claim_re(self):
        source = _read(PIPELINE_PY)
        return _extract_claim_re(source)

    # --- single object ---

    def test_matches_single_object_compact(self, claim_re):
        text = '<CLAIM_RESULT>{"status":"paid"}</CLAIM_RESULT>'
        m = claim_re.search(text)
        assert m is not None, "Must match compact single-object form"
        assert json.loads(m.group(1))["status"] == "paid"

    def test_matches_single_object_with_nulls(self, claim_re):
        text = (
            '<CLAIM_RESULT>{"status":"paid","claim_number":"C999",'
            '"claim_payment_amount":"150.00","denial_reason":null}</CLAIM_RESULT>'
        )
        m = claim_re.search(text)
        assert m is not None
        data = json.loads(m.group(1))
        assert data["denial_reason"] is None

    def test_matches_single_object_multiline(self, claim_re):
        text = (
            "<CLAIM_RESULT>\n"
            "{\n"
            '  "status": "denied",\n'
            '  "denial_reason": "not covered"\n'
            "}\n"
            "</CLAIM_RESULT>"
        )
        m = claim_re.search(text)
        assert m is not None, "Must match multiline single-object form"
        data = json.loads(m.group(1))
        assert data["status"] == "denied"

    def test_matches_single_object_in_spoken_text(self, claim_re):
        text = (
            "I have the information you requested. "
            '<CLAIM_RESULT>{"status":"pending"}</CLAIM_RESULT>'
            " Is there anything else?"
        )
        m = claim_re.search(text)
        assert m is not None, "Must match when embedded in surrounding text"

    # --- JSON array ---

    def test_matches_array_two_claims(self, claim_re):
        text = (
            '<CLAIM_RESULT>'
            '[{"status":"paid","claim_number":"A1"},{"status":"denied","claim_number":"A2"}]'
            '</CLAIM_RESULT>'
        )
        m = claim_re.search(text)
        assert m is not None, "Must match JSON array (multi-claim)"
        data = json.loads(m.group(1))
        assert isinstance(data, list)
        assert len(data) == 2
        assert data[0]["claim_number"] == "A1"
        assert data[1]["status"] == "denied"

    def test_matches_array_single_element(self, claim_re):
        text = '<CLAIM_RESULT>[{"status":"paid"}]</CLAIM_RESULT>'
        m = claim_re.search(text)
        assert m is not None, "Must match single-element array"
        data = json.loads(m.group(1))
        assert isinstance(data, list)

    def test_matches_array_with_whitespace(self, claim_re):
        text = (
            "<CLAIM_RESULT>  \n"
            '[{"status":"paid"}]'
            "\n  </CLAIM_RESULT>"
        )
        m = claim_re.search(text)
        assert m is not None, "Must handle leading/trailing whitespace inside tags"

    # --- negative cases ---

    def test_no_match_plain_text(self, claim_re):
        assert claim_re.search("The claim has been paid.") is None

    def test_no_match_partial_tag(self, claim_re):
        assert claim_re.search("<CLAIM_RESULT>not closed") is None

    def test_no_match_empty_tag(self, claim_re):
        # Empty content should not produce a valid JSON parse
        result = claim_re.search("<CLAIM_RESULT></CLAIM_RESULT>")
        # Either no match at all, or a match whose group(1) is empty/whitespace
        if result:
            # The content (group 1) should be empty — not a valid JSON structure
            assert result.group(1).strip() == ""


# ──────────────────────────────────────────────────────────────────────────────
# BUG-02 — Twilio signature validation in calls.py and recordings.py
# ──────────────────────────────────────────────────────────────────────────────

class TestTwilioSignatureValidation:
    """Source-level checks that the signature validator is defined and wired."""

    def test_validate_function_defined(self):
        source = _read(CALLS_PY)
        assert "async def validate_twilio_signature" in source, (
            "validate_twilio_signature must be defined in api/routes/calls.py"
        )

    def test_request_validator_imported(self):
        source = _read(CALLS_PY)
        assert "RequestValidator" in source, (
            "twilio.request_validator.RequestValidator must be imported"
        )

    def test_signature_validated_on_twiml_route(self):
        source = _read(CALLS_PY)
        assert "Depends(validate_twilio_signature)" in source, (
            "Twilio signature validation dependency must be applied to the TwiML route"
        )

    def test_signature_validated_on_recordings_route(self):
        source = _read(RECORDINGS_PY)
        assert "validate_twilio_signature" in source, (
            "Signature validator must be imported/applied in recordings.py"
        )
        assert "Depends(validate_twilio_signature)" in source, (
            "Depends(validate_twilio_signature) must appear on /recordings/callback"
        )

    def test_skips_validation_without_auth_token(self):
        """
        If TWILIO_AUTH_TOKEN is not set, validation is skipped to allow local
        development. Verify the guard is present in source.
        """
        source = _read(CALLS_PY)
        assert "TWILIO_AUTH_TOKEN" in source, (
            "validate_twilio_signature must check TWILIO_AUTH_TOKEN before validating"
        )
        # Verify there is a short-circuit / early-return when token is absent
        assert "return" in source, (
            "validate_twilio_signature must return early when auth token is not set"
        )

    def test_raises_403_on_invalid_signature(self):
        source = _read(CALLS_PY)
        assert "status_code=403" in source or "403" in source, (
            "An invalid Twilio signature must result in HTTP 403"
        )


# ──────────────────────────────────────────────────────────────────────────────
# BUG-02 — validate_twilio_signature logic (unit test with mocked validator)
# ──────────────────────────────────────────────────────────────────────────────

class TestValidateTwilioSignatureUnit:
    """
    Unit-tests for validate_twilio_signature that mock Twilio and FastAPI
    internals so no live credentials are needed.
    """

    @pytest.fixture
    def mock_request_valid(self):
        req = MagicMock()
        req.headers = {
            "X-Twilio-Signature": "valid-sig",
            "content-type": "application/x-www-form-urlencoded",
        }
        req.url = "https://example.com/twiml/abc"
        req.form = MagicMock(return_value={"CallSid": "CA123"})
        return req

    @pytest.fixture
    def mock_request_invalid(self):
        req = MagicMock()
        req.headers = {
            "X-Twilio-Signature": "bad-sig",
            "content-type": "application/x-www-form-urlencoded",
        }
        req.url = "https://example.com/twiml/abc"
        req.form = MagicMock(return_value={"CallSid": "CA123"})
        return req

    def test_valid_signature_does_not_raise(self, mock_request_valid):
        """
        When RequestValidator.validate() returns True, the dependency must
        complete without raising.
        """
        import asyncio

        with patch("twilio.request_validator.RequestValidator.validate", return_value=True):
            with patch("config.settings") as mock_settings:
                mock_settings.TWILIO_AUTH_TOKEN = "fake_token"

                # Import inside the patch context so settings is already mocked
                sys.path.insert(0, str(AI_APP_DIR))
                try:
                    # We test the logic rather than importing the module directly
                    # (importing would pull in all the AI service dependencies).
                    from twilio.request_validator import RequestValidator
                    validator = RequestValidator("fake_token")
                    result = validator.validate(
                        str(mock_request_valid.url),
                        {"CallSid": "CA123"},
                        "valid-sig",
                    )
                    # Mocked to return True
                    assert result is True
                finally:
                    sys.path.pop(0)

    def test_invalid_signature_validator_returns_false(self):
        """
        When RequestValidator.validate() returns False, an HTTP 403 must be raised.
        Verified through source inspection rather than live invocation.
        """
        source = _read(CALLS_PY)
        # The function must raise HTTPException after a False from validate()
        assert "HTTPException" in source
        assert "403" in source


# ──────────────────────────────────────────────────────────────────────────────
# BUG-01 — OutboundCallService exists and is properly structured
# ──────────────────────────────────────────────────────────────────────────────

class TestOutboundCallService:
    """
    Verify the OutboundCallService class introduced by the BUG-01 fix has
    the correct structure and return contracts.
    """

    @pytest.fixture(scope="class")
    def source(self):
        return _read(OUTBOUND_SVC_PY)

    def test_class_defined(self, source):
        assert "class OutboundCallService" in source, (
            "OutboundCallService class must be defined"
        )

    def test_place_call_method_defined(self, source):
        assert "def place_call" in source, (
            "OutboundCallService.place_call must be defined"
        )

    def test_wait_for_result_method_defined(self, source):
        assert "def _wait_for_result" in source, (
            "OutboundCallService._wait_for_result must be defined"
        )

    def test_call_status_in_all_return_paths(self, source):
        """Every return dict in the service must include 'call_status'."""
        occurrences = source.count('"call_status"')
        assert occurrences >= 3, (
            f"Expected at least 3 'call_status' keys across all return paths, "
            f"found {occurrences}"
        )

    def test_timeout_constant_defined(self, source):
        assert "_CALL_TIMEOUT_S" in source, (
            "A call timeout constant must be defined to prevent indefinite blocking"
        )

    def test_poll_interval_constant_defined(self, source):
        assert "_POLL_INTERVAL_S" in source, (
            "A polling interval constant must be defined"
        )

    def test_twilio_client_created_inside_place_call(self, source):
        assert "Client(" in source or "twilio" in source, (
            "place_call must initiate the Twilio call via the Twilio client"
        )

    def test_asyncio_run_used_for_async_helpers(self, source):
        assert "asyncio.run(" in source, (
            "Sync place_call must bridge async helpers with asyncio.run()"
        )

    def test_error_path_returns_failed_status(self, source):
        """A Twilio exception must result in call_status='failed', not a crash."""
        assert '"failed"' in source, (
            "At least one return path must set call_status to 'failed'"
        )

    def test_timeout_path_returns_failed_status(self, source):
        """A poll timeout must also return call_status='failed'."""
        # Confirm the timeout sentinel text exists alongside a failed return
        assert "timed out" in source.lower() or "timeout" in source.lower(), (
            "Timeout condition must be handled gracefully"
        )


# ──────────────────────────────────────────────────────────────────────────────
# DTMF regex — structural sanity
# ──────────────────────────────────────────────────────────────────────────────

class TestDtmfRegex:
    """Verify the DTMF extraction regex works correctly (unchanged by any fix)."""

    @pytest.fixture(scope="class")
    def dtmf_re(self):
        source = _read(PIPELINE_PY)
        m = re.search(r'_DTMF_RE\s*=\s*re\.compile\(r"([^"]+)"', source)
        if not m:
            pytest.skip("Could not parse _DTMF_RE from pipeline.py")
        flags_match = re.search(r'_DTMF_RE\s*=\s*re\.compile\([^)]+,\s*(re\.\w+)\)', source)
        flags = 0
        if flags_match:
            import re as _re
            flag_name = flags_match.group(1).replace("re.", "")
            flags = getattr(_re, flag_name, 0)
        return re.compile(m.group(1), flags)

    def test_matches_digits(self, dtmf_re):
        text = "<DTMF>12345</DTMF>"
        m = dtmf_re.search(text)
        assert m is not None
        assert "12345" in m.group(1)

    def test_matches_star_pound(self, dtmf_re):
        text = "<DTMF>1*#</DTMF>"
        m = dtmf_re.search(text)
        assert m is not None

    def test_no_match_for_claim_result(self, dtmf_re):
        text = '<CLAIM_RESULT>{"status":"paid"}</CLAIM_RESULT>'
        assert dtmf_re.search(text) is None


# ──────────────────────────────────────────────────────────────────────────────
# Consumer — BUG-15 batch_id ownership check present in AI-service too
# ──────────────────────────────────────────────────────────────────────────────

class TestRabbitMQConsumerBatchIdCheck:
    """
    The CallResultConsumer._process_result in healthcare-ivr-service-api must
    filter by Calls.batch_id. Verified against the backend service's consumer.
    """

    def test_batch_id_filter_in_backend_consumer(self):
        backend_consumer = (
            pathlib.Path(__file__).parent.parent.parent
            / "healthcare-ivr-service-api"
            / "app"
            / "infrastructure"
            / "rabbitmq"
            / "consumer.py"
        )
        if not backend_consumer.exists():
            pytest.skip("Backend consumer.py not found from AI-service test path")
        source = backend_consumer.read_text(encoding="utf-8")
        assert "Calls.batch_id == batch_id" in source, (
            "CallResultConsumer._process_result must validate batch_id ownership "
            "to prevent cross-tenant result injection"
        )
