"""Structured claim context and IVR state for the hot-path LLM context."""
from __future__ import annotations

import datetime
import re
from enum import Enum

from pydantic import BaseModel

from domain.models.claim import ClaimStatusRequest

# ── Spoken-English date helpers ───────────────────────────────────────────────

_ONES = [
    "", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]

_DAY_ORDINALS = {
    1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth",
    6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth",
    11: "eleventh", 12: "twelfth", 13: "thirteenth", 14: "fourteenth",
    15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
    19: "nineteenth", 20: "twentieth", 21: "twenty-first", 22: "twenty-second",
    23: "twenty-third", 24: "twenty-fourth", 25: "twenty-fifth", 26: "twenty-sixth",
    27: "twenty-seventh", 28: "twenty-eighth", 29: "twenty-ninth", 30: "thirtieth",
    31: "thirty-first",
}


def _tens_spoken(n: int) -> str:
    if n < 20:
        return _ONES[n]
    t, o = divmod(n, 10)
    return _TENS[t] + ("-" + _ONES[o] if o else "")


def _year_spoken(year: int) -> str:
    """1950 → 'nineteen fifty', 1905 → 'nineteen oh five', 1900 → 'nineteen hundred'."""
    century, rem = divmod(year, 100)
    c = _tens_spoken(century)
    if rem == 0:
        return f"{c} hundred"
    if rem < 10:
        return f"{c} oh {_ONES[rem]}"
    return f"{c} {_tens_spoken(rem)}"


def _dob_spoken(date_str: str) -> str:
    """
    Convert a date string to IVR-ready spoken English.
    '11/29/1950' → 'November twenty-ninth nineteen fifty'
    Falls back to the raw string if parsing fails.
    """
    s = date_str.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            d = datetime.datetime.strptime(s, fmt).date()
            return f"{d.strftime('%B')} {_DAY_ORDINALS[d.day]} {_year_spoken(d.year)}"
        except (ValueError, KeyError):
            continue
    return date_str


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
    date_of_birth_spoken: str  # pre-computed spoken form, e.g. "November twenty-ninth nineteen fifty"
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
                date_of_birth_spoken=_dob_spoken(req.patient_date_of_birth),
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
