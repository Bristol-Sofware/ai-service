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

import re
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from domain.models.claim_context import IVRState
    from domain.models.session import CallSession

logger = structlog.get_logger()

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
    r"\bsponsor\s+number\b|\bmember\s+id\b|\bbeneficiary\b", re.IGNORECASE
)
_CONFIRMATION_RE = re.compile(
    r"\bcorrect\?|\bis that correct\b|\bdid i hear\b|\bis that right\b", re.IGNORECASE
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

    claim_section = f"""
==========================================================
CLAIM CONTEXT
==========================================================

PATIENT:
  Name: {ctx.patient.name}
  Date of Birth: {ctx.patient.date_of_birth}
  Address: {ctx.patient.address or 'not provided'}

INSURANCE:
  Name: {ctx.insurance.name}
  Phone: {ctx.insurance.phone_number}
  Policy ID / Sponsor Number / DBN: {ctx.insurance.policy_id}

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

==========================================================
CURRENT IVR STATE
==========================================================

{session.ivr_state.name}
"""

    return IVR_POLICY + claim_section
