import re
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

EMAIL_REGEX = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

PRIORITY_GROUPS = (
    "General",
    "Senior Citizen",
    "Pregnant",
    "PWD",
    "Infant/Pediatric",
)

DISPOSITIONS = (
    "Treated & Discharged",
    "For Follow-Up",
    "Referred to Hospital/RHU",
)

VERIFICATION_STATUSES = ("Pending", "Verified", "Rejected")
ATTENDANCE_STATUSES = ("Scheduled", "Waiting", "Done", "No-Show")


def is_valid_email(value: Optional[str]) -> bool:
    if not value:
        return False
    email = value.strip()
    if len(email) > 100 or ".." in email or email.startswith(".") or email.endswith("."):
        return False
    if not EMAIL_REGEX.match(email):
        return False
    _, domain = email.rsplit("@", 1)
    tld = domain.rsplit(".", 1)[-1]
    if len(tld) < 2 or not tld.isalpha():
        return False
    return True


def normalize_purok_address(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if val.isdigit():
        num = int(val)
        if 1 <= num <= 10:
            return f"Purok {num}, Brgy. Bayog"
    m = re.match(r"^purok\s*(\d{1,2})(?:\s*,?\s*brgy\.?\s*bayog)?$", val, flags=re.IGNORECASE)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 10:
            return f"Purok {num}, Brgy. Bayog"
    return val


class PublicResidentRegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=100, description="Resident full name")
    birthdate: date = Field(..., description="Date of birth (YYYY-MM-DD, cannot be in the future)")
    sex: Literal["Male", "Female"] = Field(..., description="Biological sex")
    purok: str = Field(..., description="Purok 1 through Purok 10 (e.g. 'Purok 3, Brgy. Bayog' or '3')")
    priority_group: Literal[
        "General", "Senior Citizen", "Pregnant", "PWD", "Infant/Pediatric"
    ] = Field(default="General", description="Clinical priority group")
    allergies: Optional[str] = Field(default=None, max_length=255, description="Known allergies, if any")
    contact: Optional[str] = Field(default=None, max_length=30, description="Mobile/contact number")
    email: Optional[str] = Field(default=None, max_length=100, description="Email address")
    consent: bool = Field(..., description="RA 10173 Data Privacy Act consent (must be true)")

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        cleaned = re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", v.strip()))
        if len(cleaned) < 2:
            raise ValueError("Full name is required.")
        return cleaned

    @field_validator("birthdate")
    @classmethod
    def validate_birthdate(cls, v: date) -> date:
        if v > date.today():
            raise ValueError("Birthdate cannot be in the future.")
        return v

    @field_validator("purok")
    @classmethod
    def validate_purok(cls, v: str) -> str:
        norm = normalize_purok_address(v)
        m = re.match(r"^Purok (\d{1,2}), Brgy\. Bayog$", norm)
        if not m or not (1 <= int(m.group(1)) <= 10):
            raise ValueError("Purok must be between Purok 1 and Purok 10, Brgy. Bayog.")
        return norm

    @field_validator("allergies", "contact", "email", mode="before")
    @classmethod
    def strip_optional(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    @model_validator(mode="after")
    def validate_contact_email_and_consent(self) -> "PublicResidentRegisterRequest":
        if not self.consent:
            raise ValueError("Consent under RA 10173 (Data Privacy Act) is required.")
        if not self.contact and not self.email:
            raise ValueError("Please provide at least a Contact Number or an Email Address.")
        if self.email and not is_valid_email(self.email):
            raise ValueError("Please enter a valid email address (e.g. name@example.com).")
        return self


class PatientVerifyRequest(BaseModel):
    status: Literal["Verified", "Rejected"] = Field(..., description="New verification status")
    rejection_reason: Optional[str] = Field(
        default=None, max_length=255, description="Optional reason when rejecting a registration"
    )

    @field_validator("rejection_reason", mode="before")
    @classmethod
    def clean_reason(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None


class CompleteCheckupRequest(BaseModel):
    attending_provider: Optional[str] = Field(
        default=None, max_length=100, description="Attending doctor, midwife, or nurse"
    )
    bp: Optional[str] = Field(default=None, max_length=20, description="Blood pressure (e.g. 120/80)")
    temperature: Optional[str] = Field(default=None, max_length=20, description="Temperature in °C (e.g. 36.8)")
    weight_kg: Optional[str] = Field(default=None, max_length=20, description="Weight in kg")
    diagnosis: str = Field(..., min_length=1, max_length=2000, description="Clinical findings or diagnosis")
    treatment: Optional[str] = Field(
        default=None, max_length=2000, description="Treatment, medicine, or vaccine dose given"
    )
    disposition: Literal[
        "Treated & Discharged", "For Follow-Up", "Referred to Hospital/RHU"
    ] = Field(default="Treated & Discharged", description="Patient disposition")
    follow_up_date: Optional[date] = Field(default=None, description="Optional follow-up date (YYYY-MM-DD)")

    @field_validator("attending_provider", "bp", "temperature", "weight_kg", "treatment", mode="before")
    @classmethod
    def clean_opt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    @field_validator("diagnosis")
    @classmethod
    def clean_diagnosis(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Findings / Diagnosis is required.")
        return s
