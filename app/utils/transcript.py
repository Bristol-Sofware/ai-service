"""Format a raw conversation_history list into a human-readable call transcript."""
import re

_DTMF_RE = re.compile(r"<DTMF>([\d*#]+)</DTMF>", re.IGNORECASE)


def format_call_transcript(raw_transcript: list[dict]) -> str:
    """
    Convert conversation_history turns into a labeled transcript string.

    IVR turns  (role=user)      → "IVR:  <text>"
    SPAI turns (role=assistant) → "SPAI:  <text>"  (DTMF shown as [Pressed: digits])
    """
    lines = []
    for turn in raw_transcript:
        role = turn.get("role", "")
        content = (turn.get("content") or "").strip()
        if not content:
            continue

        if role == "user":
            lines.append(f"IVR:  {content}")
        elif role == "assistant":
            dtmf_match = _DTMF_RE.search(content)
            if dtmf_match:
                lines.append(f"SPAI:  [Pressed: {dtmf_match.group(1)}]")
            else:
                lines.append(f"SPAI:  {content}")
        else:
            lines.append(f"{role}:  {content}")

    return "\n".join(lines)
