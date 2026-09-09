"""
Post-call AI smart summary generator.

Calls GPT-4o mini after a call completes to produce:
  - summary: a 2-4 sentence narrative of the call outcome
  - additional_claim_info: structured key/value dict of any extra claim
    details mentioned by the IVR that are not already in collected_fields
    (e.g. denial codes, processing timelines, re-submission notes).

Returns (None, {}) on any failure so the caller can proceed without blocking.
"""
import json

import structlog
from openai import AsyncOpenAI

from config import settings

logger = structlog.get_logger()

_client: AsyncOpenAI | None = None

_SYSTEM_PROMPT = (
    "You are a healthcare billing assistant reviewing a completed IVR call to an insurance payer. "
    "Generate a structured JSON summary with exactly two keys:\n"
    '- "summary": A concise 2-4 sentence narrative covering what was asked, what the IVR responded, '
    "and the final outcome (claim status, payment info, or reason for failure).\n"
    '- "additional_claim_info": A flat JSON object (snake_case keys, string values) containing any '
    "extra claim details the IVR mentioned that were NOT already captured in the collected fields "
    "(e.g. denial codes, check mailing date, re-submission address, timelines, reference numbers). "
    "Return {} if nothing additional was found.\n"
    "Return ONLY valid JSON — no markdown, no extra text."
)


def _client_instance() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=settings.LLM_API_KEY,
            base_url=settings.LLM_BASE_URL,
        )
    return _client


async def generate_call_summary(
    formatted_transcript: str | None,
    collected_fields: dict,
    claim_context: dict | None,
) -> tuple[str | None, dict]:
    """
    Return (summary_text, additional_claim_info).
    On any error returns (None, {}).
    """
    if not formatted_transcript:
        return None, {}

    context_parts: list[str] = []
    if claim_context:
        for key in (
            "patient_name",
            "insurance_name",
            "provider_name",
            "procedure_date",
            "claim_billed_amount",
        ):
            val = claim_context.get(key)
            if val:
                context_parts.append(f"{key}: {val}")

    user_msg = "Call context:\n"
    if context_parts:
        user_msg += "\n".join(context_parts) + "\n"
    user_msg += (
        f"\nCollected fields: {json.dumps(collected_fields) if collected_fields else 'none'}"
        f"\n\nCall transcript:\n{formatted_transcript}"
    )

    try:
        response = await _client_instance().chat.completions.create(
            model=settings.LLM_MODEL,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.2,
            max_tokens=500,
            response_format={"type": "json_object"},
        )
        raw = response.choices[0].message.content or "{}"
        data = json.loads(raw)
        summary = data.get("summary") or None
        additional = data.get("additional_claim_info") or {}
        if not isinstance(additional, dict):
            additional = {}
        # Coerce all values to strings for consistent storage
        additional = {str(k): str(v) for k, v in additional.items() if v is not None}
        logger.info("summary_service.generated", has_summary=bool(summary), extra_fields=len(additional))
        return summary, additional
    except Exception as exc:
        logger.warning("summary_service.generate_failed", error=str(exc))
        return None, {}
