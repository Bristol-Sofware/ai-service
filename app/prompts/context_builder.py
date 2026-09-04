"""
Compact LLM context builder.

Assembles the system prompt from:
  1. Immutable IVR policy (static constant — never changes between calls)
  2. Structured claim context (loaded once at call start from Redis)
  3. Current IVR state (updated after each IVR turn)

Also provides:
  - infer_next_state()  — lightweight keyword match on IVR utterance text
  - update_state()      — mutates session.ivr_state and logs the transition
  - LLM_CONTEXT_TURNS   — max conversation turns sent to LLM (full history kept)
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from domain.models.claim_context import IVRState
    from domain.models.session import CallSession

logger = structlog.get_logger()


def _build_claim_result_json(template_fields: list) -> str:
    """
    Build the <CLAIM_RESULT> JSON schema from the template's field_keys.
    Root field (no parent) is represented by the fixed "status" key so the
    LLM uses a consistent name that handler.py can remap to the actual
    template root field_key.  Child fields use their exact template field_key
    names so they match CallCollectedField lookups directly.
    """
    schema: dict = {"status": ""}
    for tf in template_fields:
        if tf.get("parent_field_id"):  # child fields only
            schema[tf["field_key"]] = None
    if len(schema) == 1:
        # No child fields in template — fall back to generic schema
        schema.update({
            "claim_processed_date": None,
            "claim_service_date": None,
            "claim_number": None,
            "claim_billed_amount": None,
            "claim_payment_amount": None,
            "check_number": None,
            "check_cashed_date": None,
            "reference_number": None,
            "denial_reason": None,
        })
    return json.dumps(schema, indent=4)

LLM_CONTEXT_TURNS = 6

# ── State inference patterns (case-insensitive) ───────────────────────────────

_CLAIM_RESULT_RE = re.compile(
    r"\b(paid|denied|pending|processing|returned|rejected|duplicate"
    r"|unable to locate|not found|no matching)\b",
    re.IGNORECASE,
)
_DOB_RE = re.compile(r"\bdate of birth\b|birthday", re.IGNORECASE)
_DOS_RE = re.compile(r"\bdate of service\b", re.IGNORECASE)
_TAX_ID_RE = re.compile(
    r"\btax\s+id\b|\btax\s+identification\b|\bfederal\s+tax\b", re.IGNORECASE
)
_MEMBER_ID_RE = re.compile(
    r"\bsponsor\s+number\b|\bmember\s+id\b|\bbeneficiary\b|\bcustomer\s+id\b", re.IGNORECASE
)
_CONFIRMATION_RE = re.compile(
    r"\bcorrect\?|\bis that correct\b|\bdid i hear\b|\bis that right\b|\bright\?",
    re.IGNORECASE,
)
_MAIN_MENU_RE = re.compile(
    r"\bpress\s+\d\b|\bfor claim status\b|\bmain menu\b", re.IGNORECASE
)


def infer_next_state(text: str, current_state: "IVRState") -> "IVRState":
    """
    Infer next IVR state from the latest IVR utterance.
    Returns current_state unchanged when no pattern matches.
    Priority: claim_result > confirmation > DOB > DOS > tax_id > member_id > menu.
    """
    from domain.models.claim_context import IVRState

    if _CLAIM_RESULT_RE.search(text):
        return IVRState.CLAIM_RESULT
    if _CONFIRMATION_RE.search(text):
        return IVRState.CONFIRMATION
    if _DOB_RE.search(text):
        return IVRState.DOB
    if _DOS_RE.search(text):
        return IVRState.DATE_OF_SERVICE
    if _TAX_ID_RE.search(text):
        return IVRState.TAX_ID
    if _MEMBER_ID_RE.search(text):
        return IVRState.MEMBER_ID
    if _MAIN_MENU_RE.search(text):
        # Don't regress from late-stage states back to MAIN_MENU. "press 1"
        # appears in many IVR result announcements ("your claim is paid. Press
        # 1 to repeat") — that must not clobber a CLAIM_RESULT or CONFIRMATION
        # state that was just detected on the same turn.
        _no_regress = {"claim_result", "confirmation", "complete", "failed"}
        if current_state.value not in _no_regress:
            return IVRState.MAIN_MENU
    return current_state


def update_state(session: "CallSession", next_state: "IVRState") -> bool:
    """
    Advance session.ivr_state to next_state if it changed.
    Logs the transition and returns True if state changed, False otherwise.
    """
    if session.ivr_state is next_state:
        return False
    logger.info(
        "CALL_STATE",
        call_id=session.call_id,
        previous_state=session.ivr_state.value,
        next_state=next_state.value,
    )
    session.ivr_state = next_state
    return True


def build_system_prompt(session: "CallSession") -> str:
    """
    Assemble the compact LLM system prompt from static policy + claim context + state.
    Falls back to raw IVR_POLICY when no claim context is loaded.
    """
    from prompts.ivr_policy import IVR_POLICY

    if session.claim_context is None:
        return IVR_POLICY

    ctx = session.claim_context

    # Pre-compute digits-only version of member ID so the LLM can compare
    # IVR readbacks (which use dashes/grouping) without re-stripping letters.
    _policy_digits = re.sub(r"[^0-9]", "", ctx.insurance.policy_id)

    # Build the billed amount as DTMF digits (strip $ and decimal point).
    _billed_digits = re.sub(r"[^\d]", "", ctx.claim.billed_amount)

    # Build a spoken version of the billed amount for voice mode.
    # Simple heuristic: split on '.' to get dollars and cents.
    try:
        _dollars, _cents = ctx.claim.billed_amount.replace("$", "").replace(",", "").split(".")
        _spoken_amount = f"{int(_dollars)} dollars and {int(_cents):02d} cents"
    except Exception:
        _spoken_amount = ctx.claim.billed_amount

    claim_result_json = _build_claim_result_json(session.template_fields)

    multi_claim_note = ""
    if session.expected_claim_count > 1:
        collected = len(session.collected_claims)
        remaining = session.expected_claim_count - collected
        multi_claim_note = f"""
==========================================================
MULTI-CLAIM SESSION
==========================================================
The IVR announced {session.expected_claim_count} claims total. {collected} collected so far, {remaining} remaining.
- Output <CLAIM_RESULT> for each new top-level claim announcement.
- When asked "would you like claim line details?" or similar → say No and move on to the next claim.
  Line-detail readings inflate the claim count and cause early call termination.
- The call continues until all {session.expected_claim_count} claims are collected.
"""

    claim_section = f"""
{multi_claim_note}==========================================================
CLAIM CONTEXT
==========================================================

PATIENT:
  Name: {ctx.patient.name}
  Date of Birth: {ctx.patient.date_of_birth}
  Date of Birth (spoken — use this EXACTLY, word for word): {ctx.patient.date_of_birth_spoken}
  Address: {ctx.patient.address or 'not provided'}

INSURANCE:
  Name: {ctx.insurance.name}
  Policy ID / Sponsor Number / DBN: {ctx.insurance.policy_id}
  Policy ID digits only (for DTMF entry and confirming IVR readback): {_policy_digits}

PROVIDER:
  Name: {ctx.provider.name}
  Tax ID: {ctx.provider.tax_id}
  NPI: {ctx.provider.npi}
  PTAN: {ctx.provider.ptan or 'not provided'}
  Practice Name: {ctx.provider.practice_name or 'not provided'}
  Practice NPI: {ctx.provider.practice_npi or 'not provided'}

CLAIM:
  Date of Service: {ctx.claim.date_of_service}
  Date of Service MMDDYYYY (for DTMF): {ctx.claim.date_of_service_mmddyyyy}
  Billed Amount: {ctx.claim.billed_amount}
  Billed Amount DTMF digits (no $ or decimal): {_billed_digits}
  Billed Amount spoken (voice mode): {_spoken_amount}

==========================================================
CURRENT IVR STATE
==========================================================

{session.ivr_state.name}

==========================================================
CLAIM RESULT FORMAT (OVERRIDES ALL EARLIER FORMATS — USE THIS ONLY)
==========================================================

For each claim the IVR announces, output IMMEDIATELY and ONLY:

<CLAIM_RESULT>
{claim_result_json}
</CLAIM_RESULT>

For multiple claims: output one <CLAIM_RESULT> block per claim as each is announced.
The call continues after intermediate claims — output the next <CLAIM_RESULT> when the IVR reads the next claim.

Populate ONLY what the IVR explicitly stated. Use null for fields not mentioned.
"status" must be one of: paid, pending, processing, denied, rejected, returned, duplicate, not_found, unable_to_locate
Amounts: always two decimal places (e.g. 354.84).
"""

    return IVR_POLICY + claim_section
