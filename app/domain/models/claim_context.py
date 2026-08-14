"""Structured claim context and IVR state for the hot-path LLM context."""
from __future__ import annotations

import re
from enum import Enum

from pydantic import BaseModel

from domain.models.claim import ClaimStatusRequest


class IVRState(str, Enum):
    INITIAL = "initial"
    MAIN_MENU = "main_menu"
    CLAIM_STATUS_MENU = "claim_status_menu"
    TAX_ID = "tax_id"
    MEMBER_ID = "member_id"
    CLAIM_ID = "claim_id"
    DOB = "dob"
    DATE_OF_SERVICE = "date_of_service"
    CONFIRMATION = "confirmation"
    CLAIM_RESULT = "claim_result"
    COMPLETE = "complete"
    FAILED = "failed"


class PatientInfo(BaseModel):
    name: str
    date_of_birth: str
    address: str | None = None


class InsuranceInfo(BaseModel):
    name: str
    phone_number: str
    policy_id: str


class ProviderInfo(BaseModel):
    name: str
    npi: str
    tax_id: str
    ptan: str | None = None
    phone_number: str | None = None
    practice_name: str | None = None
    practice_address: str | None = None
    practice_npi: str | None = None
    callback_number: str | None = None


class ClaimInfo(BaseModel):
    date_of_service: str
    date_of_service_mmddyyyy: str
    billed_amount: str


def _to_mmddyyyy(date_str: str) -> str:
    date_str = date_str.strip()
    m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", date_str)
    if m:
        return f"{int(m.group(2)):02d}{int(m.group(3)):02d}{m.group(1)}"
    m = re.match(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", date_str)
    if m:
        return f"{int(m.group(1)):02d}{int(m.group(2)):02d}{m.group(3)}"
    if re.match(r"^\d{8}$", date_str):
        return date_str
    return date_str


class ClaimContext(BaseModel):
    patient: PatientInfo
    insurance: InsuranceInfo
    provider: ProviderInfo
    claim: ClaimInfo

    @classmethod
    def from_request(cls, req: ClaimStatusRequest) -> "ClaimContext":
        return cls(
            patient=PatientInfo(
                name=req.patient_name,
                date_of_birth=req.patient_date_of_birth,
                address=req.patient_address or None,
            ),
            insurance=InsuranceInfo(
                name=req.insurance_name,
                phone_number=req.insurance_phone_number,
                policy_id=req.patient_primary_insurance_policy_id,
            ),
            provider=ProviderInfo(
                name=req.provider_name,
                npi=req.provider_npi,
                tax_id=req.provider_tax_id,
                ptan=req.provider_ptan or None,
                phone_number=req.provider_phone_number or None,
                practice_name=req.provider_practice_name or None,
                practice_address=req.provider_practice_address or None,
                practice_npi=req.provider_practice_npi or None,
                callback_number=req.provider_callback_number or None,
            ),
            claim=ClaimInfo(
                date_of_service=req.procedure_date,
                date_of_service_mmddyyyy=_to_mmddyyyy(req.procedure_date),
                billed_amount=req.claim_billed_amount,
            ),
        )
