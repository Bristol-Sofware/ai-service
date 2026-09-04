"""Domain models for claim-status calls."""
from pydantic import BaseModel, field_validator


class ClaimStatusRequest(BaseModel):
    patient_name: str
    patient_date_of_birth: str
    patient_address: str = ""
    insurance_name: str
    insurance_phone_number: str
    patient_primary_insurance_policy_id: str
    provider_name: str
    provider_npi: str
    provider_ptan: str = ""
    provider_tax_id: str
    provider_phone_number: str = ""
    provider_practice_name: str = ""
    provider_practice_address: str = ""
    provider_practice_npi: str = ""
    procedure_date: str
    claim_billed_amount: str
    provider_callback_number: str = ""
    call_id: str | None = None


class ClaimStatusResult(BaseModel):
    call_id: str
    status: str                           # pending | complete | failed
    claim_processed_date: str | None = None
    claim_service_date: str | None = None
    claim_number: str | None = None
    claim_billed_amount: str | None = None
    claim_payment_amount: str | None = None
    check_number: str | None = None
    check_cashed_date: str | None = None
    disposition: str | None = None        # paid via EFT, check, etc.
    reference_number: str | None = None
    denial_reason: str | None = None
    claims: list[dict] | None = None      # populated when IVR returns multiple claims
    raw_transcript: list[dict] = []
    formatted_transcript: str | None = None

    @field_validator(
        "claim_processed_date", "claim_service_date", "claim_number",
        "claim_billed_amount", "claim_payment_amount", "check_number",
        "check_cashed_date", "disposition", "reference_number", "denial_reason",
        mode="before",
    )
    @classmethod
    def _coerce_to_str(cls, v: object) -> str | None:
        if v is None:
            return None
        return str(v) if not isinstance(v, str) else v
