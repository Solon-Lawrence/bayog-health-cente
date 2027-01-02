import re
from datetime import date
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

EMAIL_REGEX = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

RESERVED_INVALID_TLDS = {"invalid", "localhost", "local", "test", "example", "arpa"}

ALLOWED_NAME_EXTRA_CHARS = set(" .,-'’")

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

NKA_VALUES = {
    "none",
    "nka",
    "nkda",
    "no known allergies",
    "no known allergy",
    "no allergies",
    "no allergy",
    "wala",
    "n/a",
    "na",
}

_GARBAGE_ALLERGY_TOKENS = {
    "lol",
    "lmao",
    "haha",
    "hehe",
    "idk",
    "dunno",
    "asdf",
    "qwerty",
    "joke",
    "blah",
    "none?",
    "n/a?",
}


def validate_allergies(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """
    Validate optional allergy text.
    - Blank / None -> (None, None) (Unknown / not yet documented)
    - Recognized NKA tokens ('None', 'NKA', 'NKDA', 'No known allergies', etc.) -> valid
    - Documented allergies -> must be 2-255 chars, >= 2 letters, not single-letter spam or joke text.
    """
    if value is None:
        return None, None
    s = re.sub(r"\s+", " ", str(value).replace("\x00", "")).strip()
    if not s:
        return None, None
    if len(s) > 255:
        return None, "Allergies must be 255 characters or fewer."
    norm_l = re.sub(r"[\s.]+", " ", s.lower()).strip()
    if norm_l in NKA_VALUES:
        return s, None
    letters = [ch.lower() for ch in s if ch.isalpha()]
    if len(s) < 2 or len(letters) < 2:
        return None, "Allergies must contain a real allergy name (at least 2 letters), 'None' for NKA, or be left blank if unknown."
    if len(set(letters)) == 1 and len(letters) >= 2:
        return None, "Please enter a valid allergy description (or 'None' for NKA, or leave blank if unknown)."
    if norm_l in _GARBAGE_ALLERGY_TOKENS or re.search(r"[<>{}|\\^~`]", s):
        return None, "Please enter a valid clinical allergy name (or 'None' for NKA, or leave blank if unknown)."
    return s, None


def calc_age_years(birthdate: date, ref: Optional[date] = None) -> int:
    today = ref or date.today()
    years = today.year - birthdate.year - ((today.month, today.day) < (birthdate.month, birthdate.day))
    return max(0, years)


def is_valid_email(value: Optional[str], allow_local: bool = False) -> bool:
    if not value:
        return False
    email = value.strip()
    if len(email) > 100 or ".." in email or email.startswith(".") or email.endswith("."):
        return False
    if not EMAIL_REGEX.match(email):
        return False
    local_part, domain = email.rsplit("@", 1)
    if len(local_part) > 64 or len(domain) > 253 or local_part.endswith("."):
        return False
    tld = domain.rsplit(".", 1)[-1].lower()
    if len(tld) < 2 or not tld.isalpha():
        return False
    if not allow_local and tld in RESERVED_INVALID_TLDS:
        return False
    return True


def normalize_ph_mobile(value: Optional[str]) -> Optional[str]:
    """
    Validate and normalize a Philippine mobile number to 11-digit 09XXXXXXXXX format.
    Accepts 09XXXXXXXXX or +639XXXXXXXXX (with optional spaces/hyphens/parentheses).
    Rejects non-numeric junk, wrong lengths, wrong prefixes, and obvious fake/spam patterns
    (e.g. 09000000000, 09999999999, 09090909090).
    Returns None if empty or invalid.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    # Reject letters or unexpected symbols before stripping formatting
    if not re.fullmatch(r"\+?[\d\s\-()]+", raw):
        return None
    has_plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if has_plus:
        if len(digits) == 12 and digits.startswith("639"):
            norm = "0" + digits[2:]
        else:
            return None
    else:
        if len(digits) == 11 and digits.startswith("09"):
            norm = digits
        elif len(digits) == 12 and digits.startswith("639"):
            norm = "0" + digits[2:]
        else:
            return None

    # Reject obvious fake/spam patterns: all identical digits after '09' or <= 2 unique digits overall
    if len(set(norm[2:])) == 1 or len(set(norm)) <= 2:
        return None
    return norm


def is_valid_contact(value: Optional[str]) -> bool:
    if value is None or not str(value).strip():
        return True
    return normalize_ph_mobile(value) is not None


def clean_person_name(value: Optional[str]) -> str:
    return re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", (value or "").replace("\x00", "").strip()))


def is_valid_person_name(value: Optional[str]) -> bool:
    """
    Validate a human name (full_name, head_name, doctor, attending_provider).
    Must be 2-100 chars, contain at least 2 alphabetic letters, and only contain
    letters, spaces, periods, hyphens, commas, or apostrophes.
    """
    s = clean_person_name(value)
    if len(s) < 2 or len(s) > 100:
        return False
    letter_count = sum(1 for ch in s if ch.isalpha())
    if letter_count < 2:
        return False
    return all(ch.isalpha() or ch in ALLOWED_NAME_EXTRA_CHARS for ch in s)


def validate_clinical_priority(birthdate: date, sex: str, priority_group: str) -> Optional[str]:
    """
    Enforce medically consistent age & sex rules for clinical priority groups.
    Returns an error message string if invalid, or None if valid.
    """
    age = calc_age_years(birthdate)
    if priority_group == "Senior Citizen" and age < 60:
        return "Priority group 'Senior Citizen' requires the patient to be at least 60 years old."
    if priority_group == "Infant/Pediatric" and age > 17:
        return "Priority group 'Infant/Pediatric' is only applicable to patients aged 17 or younger."
    if priority_group == "Pregnant":
        if sex != "Female":
            return "Priority group 'Pregnant' is only applicable to Female patients."
        if not (12 <= age <= 55):
            return "Priority group 'Pregnant' requires a Female patient aged 12 to 55 years old."
    return None


def validate_bp(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if value is None or not str(value).strip():
        return None, None
    s = str(value).strip()
    m = re.fullmatch(r"(\d{2,3})\s*/\s*(\d{2,3})", s)
    if not m:
        return None, "Blood pressure must be in SYS/DIA format (e.g. 120/80)."
    systolic, diastolic = int(m.group(1)), int(m.group(2))
    if not (50 <= systolic <= 260):
        return None, "Systolic blood pressure must be between 50 and 260 mmHg."
    if not (30 <= diastolic <= 160):
        return None, "Diastolic blood pressure must be between 30 and 160 mmHg."
    if systolic <= diastolic:
        return None, "Systolic blood pressure must be greater than diastolic blood pressure."
    return f"{systolic}/{diastolic}", None


def validate_temperature(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if value is None or not str(value).strip():
        return None, None
    s = str(value).strip()
    if not re.fullmatch(r"\d{1,2}(?:\.\d{1,2})?", s):
        return None, "Temperature must be a valid decimal between 30.0 and 45.0 °C (e.g. 36.8)."
    val = float(s)
    if not (30.0 <= val <= 45.0):
        return None, "Temperature must be between 30.0 and 45.0 °C."
    if abs(val * 10 - round(val * 10)) < 1e-6:
        return f"{val:.1f}", None
    return f"{val:.2f}".rstrip("0"), None


def validate_weight_kg(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if value is None or not str(value).strip():
        return None, None
    s = str(value).strip()
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,2})?", s):
        return None, "Weight must be a valid number between 0.5 and 300.0 kg (e.g. 60.5)."
    val = float(s)
    if not (0.5 <= val <= 300.0):
        return None, "Weight must be between 0.5 and 300.0 kg."
    formatted = f"{val:.2f}".rstrip("0").rstrip(".")
    return formatted, None


def evaluate_vital_review_flags(
    bp: Optional[str] = None, temperature: Optional[str] = None
) -> List[Dict[str, str]]:
    """
    Two-tier non-diagnostic clinical review alerts for documented vital signs:
      - Tier 2 ('urgent'): Urgent Clinical Review (BP >= 180/120 or < 80/50; Temp >= 39.0°C or < 35.0°C)
      - Tier 1 ('attention'): Attention Required (BP >= 140/90 or < 90/60; Temp >= 38.0°C or < 35.5°C)
    Never auto-diagnoses or auto-prescribes, and never flags missing readings as 'Normal'.
    """
    flags: List[Dict[str, str]] = []

    bp_norm, bp_err = validate_bp(bp)
    if bp_norm and not bp_err:
        sys_v, dia_v = (int(x) for x in bp_norm.split("/"))
        if sys_v >= 180 or dia_v >= 120:
            flags.append(
                {
                    "type": "bp",
                    "tier": "urgent",
                    "level": "urgent",
                    "label": "Urgent Clinical Review: Severely Elevated BP",
                    "note": "Requires Immediate Healthcare Worker Review (Urgent)",
                }
            )
        elif sys_v < 80 or dia_v < 50:
            flags.append(
                {
                    "type": "bp",
                    "tier": "urgent",
                    "level": "urgent",
                    "label": "Urgent Clinical Review: Severely Low BP",
                    "note": "Requires Immediate Healthcare Worker Review (Urgent)",
                }
            )
        elif sys_v >= 140 or dia_v >= 90:
            flags.append(
                {
                    "type": "bp",
                    "tier": "attention",
                    "level": "danger",
                    "label": "Attention Required: Review BP (Elevated)",
                    "note": "Requires Healthcare Worker Review",
                }
            )
        elif sys_v < 90 or dia_v < 60:
            flags.append(
                {
                    "type": "bp",
                    "tier": "attention",
                    "level": "warning",
                    "label": "Attention Required: Review BP (Low)",
                    "note": "Requires Healthcare Worker Review",
                }
            )

    temp_norm, temp_err = validate_temperature(temperature)
    if temp_norm and not temp_err:
        t_val = float(temp_norm)
        if t_val >= 39.0:
            flags.append(
                {
                    "type": "temp",
                    "tier": "urgent",
                    "level": "urgent",
                    "label": "Urgent Clinical Review: High Fever",
                    "note": "Requires Immediate Healthcare Worker Review (Urgent)",
                }
            )
        elif t_val < 35.0:
            flags.append(
                {
                    "type": "temp",
                    "tier": "urgent",
                    "level": "urgent",
                    "label": "Urgent Clinical Review: Severe Hypothermia",
                    "note": "Requires Immediate Healthcare Worker Review (Urgent)",
                }
            )
        elif t_val >= 38.0:
            flags.append(
                {
                    "type": "temp",
                    "tier": "attention",
                    "level": "danger",
                    "label": "Attention Required: Review Temp (Fever)",
                    "note": "Requires Healthcare Worker Review",
                }
            )
        elif t_val < 35.5:
            flags.append(
                {
                    "type": "temp",
                    "tier": "attention",
                    "level": "warning",
                    "label": "Attention Required: Review Temp (Low)",
                    "note": "Requires Healthcare Worker Review",
                }
            )

    return flags


def has_urgent_vital_flags(bp: Optional[str] = None, temperature: Optional[str] = None) -> bool:
    return any(f.get("tier") == "urgent" for f in evaluate_vital_review_flags(bp, temperature))


def validate_urgent_disposition(
    bp: Optional[str],
    temperature: Optional[str],
    disposition: Optional[str],
    confirm_urgent_discharge: bool = False,
) -> Optional[str]:
    """
    Shared clinical disposition safety guard enforced across Queue Mark as Done,
    Walk-In Visit recording, Visit Amendment, and protected API endpoints:
      1. Requires an explicit valid disposition (never silently defaulted).
      2. If urgent clinical vital flags are present (BP >= 180/120 or < 80/50,
         Temp >= 39.0°C or < 35.0°C) and disposition is 'Treated & Discharged',
         requires explicit confirm_urgent_discharge=True.
    Returns an error message string if invalid, or None if safe to proceed.
    """
    disp = (disposition or "").strip()
    if disp not in DISPOSITIONS:
        return "Please explicitly select a patient Disposition before saving."
    if has_urgent_vital_flags(bp, temperature) and disp == "Treated & Discharged" and not confirm_urgent_discharge:
        return (
            "Urgent Clinical Review Alert: BP or Temperature is in the Urgent range. "
            "Please select 'For Follow-Up' or 'Referred to Hospital/RHU', or explicitly confirm urgent discharge."
        )
    return None


def normalize_purok_address(raw: str) -> str:
    val = (raw or "").replace("\x00", "").strip()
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
    contact: Optional[str] = Field(default=None, max_length=20, description="PH mobile number (09XXXXXXXXX or +639XXXXXXXXX)")
    email: Optional[str] = Field(default=None, max_length=100, description="Email address")
    preferred_schedule_id: Optional[int] = Field(
        default=None, ge=1, le=2147483647, description="Optional upcoming active schedule ID the resident is registering for"
    )
    consent: bool = Field(..., description="RA 10173 Data Privacy Act consent (must be true)")

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        cleaned = clean_person_name(v)
        if not is_valid_person_name(cleaned):
            raise ValueError(
                "Full name must contain at least 2 letters and only valid name characters (letters, spaces, . , - ')."
            )
        return cleaned

    @field_validator("birthdate")
    @classmethod
    def validate_birthdate(cls, v: date) -> date:
        if v > date.today():
            raise ValueError("Birthdate cannot be in the future.")
        if v < date(1900, 1, 1):
            raise ValueError("Please enter a valid birthdate (1900 or later).")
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
        s = str(v).replace("\x00", "").strip()
        return s if s else None

    @field_validator("allergies")
    @classmethod
    def check_public_allergies(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_allergies(v)
        if err:
            raise ValueError(err)
        return norm

    @model_validator(mode="after")
    def validate_contact_email_and_consent(self) -> "PublicResidentRegisterRequest":
        if not self.consent:
            raise ValueError("Consent under RA 10173 (Data Privacy Act) is required.")
        pg_err = validate_clinical_priority(self.birthdate, self.sex, self.priority_group)
        if pg_err:
            raise ValueError(pg_err)
        if not self.contact and not self.email:
            raise ValueError("Please provide at least a Contact Number or an Email Address.")
        if self.contact:
            norm_contact = normalize_ph_mobile(self.contact)
            if not norm_contact:
                raise ValueError(
                    "Contact number must be a valid 11-digit Philippine mobile number (e.g. 09123456789 or +639123456789)."
                )
            self.contact = norm_contact
        if self.email and not is_valid_email(self.email):
            raise ValueError("Please enter a valid email address (e.g. name@gmail.com).")
        return self


class PatientCreateRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=100, description="Patient full name")
    birthdate: date = Field(..., description="Date of birth (YYYY-MM-DD, cannot be in the future)")
    sex: Literal["Male", "Female"] = Field(..., description="Biological sex")
    purok: str = Field(..., description="Purok 1 through Purok 10 (e.g. 'Purok 3, Brgy. Bayog' or '3')")
    priority_group: Literal[
        "General", "Senior Citizen", "Pregnant", "PWD", "Infant/Pediatric"
    ] = Field(default="General", description="Clinical priority group")
    allergies: Optional[str] = Field(default=None, max_length=255, description="Known allergies, if any")
    contact: Optional[str] = Field(default=None, max_length=20, description="PH mobile number (09XXXXXXXXX or +639XXXXXXXXX)")
    email: Optional[str] = Field(default=None, max_length=100, description="Email address")
    household_id: Optional[int] = Field(default=None, ge=1, le=2147483647, description="Optional linked household ID")

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        cleaned = clean_person_name(v)
        if not is_valid_person_name(cleaned):
            raise ValueError(
                "Full name must contain at least 2 letters and only valid name characters (letters, spaces, . , - ')."
            )
        return cleaned

    @field_validator("birthdate")
    @classmethod
    def validate_birthdate(cls, v: date) -> date:
        if v > date.today():
            raise ValueError("Birthdate cannot be in the future.")
        if v < date(1900, 1, 1):
            raise ValueError("Please enter a valid birthdate (1900 or later).")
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
        s = str(v).replace("\x00", "").strip()
        return s if s else None

    @field_validator("allergies")
    @classmethod
    def check_patient_allergies(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_allergies(v)
        if err:
            raise ValueError(err)
        return norm

    @model_validator(mode="after")
    def validate_clinical_rules(self) -> "PatientCreateRequest":
        pg_err = validate_clinical_priority(self.birthdate, self.sex, self.priority_group)
        if pg_err:
            raise ValueError(pg_err)
        if self.contact:
            norm_contact = normalize_ph_mobile(self.contact)
            if not norm_contact:
                raise ValueError(
                    "Contact number must be a valid 11-digit Philippine mobile number (e.g. 09123456789 or +639123456789)."
                )
            self.contact = norm_contact
        if self.email and not is_valid_email(self.email):
            raise ValueError("Please enter a valid email address.")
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
        s = str(v).replace("\x00", "").strip()
        return s if s else None


class ScheduleCreateRequest(BaseModel):
    service: str = Field(..., min_length=2, max_length=100, description="Health service title")
    doctor: str = Field(..., min_length=2, max_length=100, description="Attending doctor, midwife, or nurse")
    sched_date: date = Field(..., description="Schedule date (YYYY-MM-DD, cannot be in the past)")
    sched_time: str = Field(..., description="Schedule time in 24-hour HH:MM format (e.g. '09:00')")
    place: str = Field(..., min_length=2, max_length=150, description="Service venue")
    max_slots: Optional[int] = Field(
        default=None, ge=1, le=500, description="Optional maximum patient slot capacity (null = unlimited)"
    )

    @field_validator("service", "place")
    @classmethod
    def clean_text(cls, v: str) -> str:
        s = v.replace("\x00", "").strip()
        if len(s) < 2:
            raise ValueError("Field must be at least 2 characters.")
        return s

    @field_validator("doctor")
    @classmethod
    def validate_doctor(cls, v: str) -> str:
        cleaned = clean_person_name(v)
        if not is_valid_person_name(cleaned):
            raise ValueError(
                "Doctor / Provider name must contain at least 2 letters and only valid name characters."
            )
        return cleaned

    @field_validator("sched_date")
    @classmethod
    def validate_sched_date(cls, v: date) -> date:
        if v < date.today():
            raise ValueError("Schedule date cannot be in the past.")
        return v

    @field_validator("sched_time")
    @classmethod
    def validate_sched_time(cls, v: str) -> str:
        s = v.strip()
        m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
        if not m:
            raise ValueError("Schedule time must be in HH:MM format (e.g. 08:30).")
        h, minute = int(m.group(1)), int(m.group(2))
        if not (0 <= h <= 23 and 0 <= minute <= 59):
            raise ValueError("Schedule time must be a valid 24-hour time.")
        return f"{h:02d}:{minute:02d}:00"


class CompleteCheckupRequest(BaseModel):
    attending_provider: Optional[str] = Field(
        default=None, max_length=100, description="Attending doctor, midwife, or nurse"
    )
    bp: Optional[str] = Field(default=None, max_length=20, description="Blood pressure in SYS/DIA format (e.g. 120/80)")
    temperature: Optional[str] = Field(default=None, max_length=20, description="Temperature in °C (30.0–45.0)")
    weight_kg: Optional[str] = Field(default=None, max_length=20, description="Weight in kg (0.5–300.0)")
    diagnosis: str = Field(..., min_length=1, max_length=2000, description="Clinical findings or diagnosis")
    treatment: Optional[str] = Field(
        default=None, max_length=2000, description="Treatment, medicine, or vaccine dose given"
    )
    disposition: Literal[
        "Treated & Discharged", "For Follow-Up", "Referred to Hospital/RHU"
    ] = Field(..., description="Explicit patient disposition (required — never silently defaulted)")
    confirm_urgent_discharge: bool = Field(
        default=False,
        description="Must be true to confirm 'Treated & Discharged' when an Urgent vital alert is present",
    )
    referral_details: Optional[str] = Field(
        default=None, max_length=255, description="Optional referral destination and reason (e.g. Bayog RHU / Hospital)"
    )
    follow_up_date: Optional[date] = Field(default=None, description="Optional follow-up date (YYYY-MM-DD)")
    send_summary_email: bool = Field(
        default=True,
        description="Send a digital check-up & follow-up summary email if patient has an email on file",
    )
    include_clinical_details: bool = Field(
        default=False,
        description="Include diagnosis & treatment in the summary email (off by default for RA 10173 privacy)",
    )

    @field_validator("attending_provider", "bp", "temperature", "weight_kg", "treatment", "referral_details", mode="before")
    @classmethod
    def clean_opt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).replace("\x00", "").strip()
        return s if s else None

    @field_validator("attending_provider")
    @classmethod
    def validate_provider(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = clean_person_name(v)
        if not is_valid_person_name(cleaned):
            raise ValueError("Attending provider name must contain at least 2 letters and only valid name characters.")
        return cleaned

    @field_validator("bp")
    @classmethod
    def check_bp(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_bp(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("temperature")
    @classmethod
    def check_temp(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_temperature(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("weight_kg")
    @classmethod
    def check_weight(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_weight_kg(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("diagnosis")
    @classmethod
    def clean_diagnosis(cls, v: str) -> str:
        s = v.replace("\x00", "").strip()
        if not s:
            raise ValueError("Findings / Diagnosis is required.")
        return s

    @field_validator("follow_up_date")
    @classmethod
    def validate_follow_up(cls, v: Optional[date]) -> Optional[date]:
        if v is not None and v < date.today():
            raise ValueError("Follow-up date cannot be in the past.")
        return v


class VisitCreateRequest(BaseModel):
    visit_date: date = Field(..., description="Visit date (YYYY-MM-DD, cannot be in the future)")
    reason: str = Field(..., min_length=2, max_length=255, description="Chief complaint / reason for visit")
    attending_provider: Optional[str] = Field(default=None, max_length=100)
    bp: Optional[str] = Field(default=None, max_length=20, description="Blood pressure in SYS/DIA format (e.g. 120/80)")
    temperature: Optional[str] = Field(default=None, max_length=20, description="Temperature in °C (30.0–45.0)")
    weight_kg: Optional[str] = Field(default=None, max_length=20, description="Weight in kg (0.5–300.0)")
    diagnosis: Optional[str] = Field(default=None, max_length=2000)
    treatment: Optional[str] = Field(default=None, max_length=2000)
    disposition: Literal[
        "Treated & Discharged", "For Follow-Up", "Referred to Hospital/RHU"
    ] = Field(default="Treated & Discharged")
    confirm_urgent_discharge: bool = Field(
        default=False,
        description="Must be true to confirm 'Treated & Discharged' when an Urgent vital alert is present",
    )
    referral_details: Optional[str] = Field(
        default=None, max_length=255, description="Optional referral destination and reason"
    )
    follow_up_date: Optional[date] = Field(default=None)

    @field_validator("attending_provider", "bp", "temperature", "weight_kg", "diagnosis", "treatment", "referral_details", mode="before")
    @classmethod
    def clean_opt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).replace("\x00", "").strip()
        return s if s else None

    @field_validator("attending_provider")
    @classmethod
    def validate_provider(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = clean_person_name(v)
        if not is_valid_person_name(cleaned):
            raise ValueError("Attending provider name must contain at least 2 letters and only valid name characters.")
        return cleaned

    @field_validator("bp")
    @classmethod
    def check_bp(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_bp(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("temperature")
    @classmethod
    def check_temp(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_temperature(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("weight_kg")
    @classmethod
    def check_weight(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_weight_kg(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, v: str) -> str:
        s = v.replace("\x00", "").strip()
        if len(s) < 2:
            raise ValueError("Reason for visit is required (at least 2 characters).")
        return s

    @field_validator("visit_date")
    @classmethod
    def validate_visit_date(cls, v: date) -> date:
        if v > date.today():
            raise ValueError("Visit date cannot be in the future.")
        return v

    @model_validator(mode="after")
    def validate_followup_after_visit(self) -> "VisitCreateRequest":
        if self.follow_up_date is not None and self.follow_up_date < self.visit_date:
            raise ValueError("Follow-up date cannot be earlier than the visit date.")
        return self


class PatientUpdateRequest(PatientCreateRequest):
    """Clinical patient profile update schema."""


class VisitUpdateRequest(VisitCreateRequest):
    """Clinical visit amendment schema requiring an explicit reason for audit trail."""

    amendment_reason: str = Field(
        ...,
        min_length=3,
        max_length=255,
        description="Short reason explaining why this saved visit record is being amended",
    )

    @field_validator("amendment_reason")
    @classmethod
    def clean_amendment_reason(cls, v: str) -> str:
        s = re.sub(r"\s+", " ", v.replace("\x00", "")).strip()
        if len(s) < 3:
            raise ValueError("Amendment reason is required (at least 3 characters).")
        return s


class TriageVitalsRequest(BaseModel):
    bp: Optional[str] = Field(default=None, max_length=20, description="Blood pressure in SYS/DIA format (e.g. 120/80)")
    temperature: Optional[str] = Field(default=None, max_length=20, description="Temperature in °C (30.0–45.0)")
    weight_kg: Optional[str] = Field(default=None, max_length=20, description="Weight in kg (0.5–300.0)")

    @field_validator("bp", "temperature", "weight_kg", mode="before")
    @classmethod
    def strip_opt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = str(v).replace("\x00", "").strip()
        return s if s else None

    @field_validator("bp")
    @classmethod
    def check_bp(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_bp(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("temperature")
    @classmethod
    def check_temp(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_temperature(v)
        if err:
            raise ValueError(err)
        return norm

    @field_validator("weight_kg")
    @classmethod
    def check_weight(cls, v: Optional[str]) -> Optional[str]:
        norm, err = validate_weight_kg(v)
        if err:
            raise ValueError(err)
        return norm

    @model_validator(mode="after")
    def require_at_least_one_vital(self) -> "TriageVitalsRequest":
        if not (self.bp or self.temperature or self.weight_kg):
            raise ValueError("Please provide at least one triage vital sign (BP, Temperature, or Weight).")
        return self


class QueueAddPatientRequest(BaseModel):
    patient_id: int = Field(..., ge=1, le=2147483647, description="Verified patient ID to enqueue")


class NoticeEmailRequest(BaseModel):
    notice_ids: List[int] = Field(
        ..., min_length=1, max_length=500, description="List of notice IDs to queue for email delivery"
    )
    resend: bool = Field(
        default=False,
        description="Set to true to explicitly resend notices already marked as Sent",
    )


class PublicStatusLookupRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=100, description="Registered full name")
    birthdate: date = Field(..., description="Registered date of birth (YYYY-MM-DD)")
    verifier: str = Field(
        ...,
        min_length=4,
        max_length=100,
        description="Last 4 digits of registered mobile number OR registered email address",
    )

    @field_validator("full_name")
    @classmethod
    def clean_lookup_name(cls, v: str) -> str:
        s = clean_person_name(v)
        if len(s) < 2:
            raise ValueError("Full name is required.")
        return s

    @field_validator("verifier")
    @classmethod
    def clean_verifier(cls, v: str) -> str:
        s = v.replace("\x00", "").strip()
        if len(s) < 4:
            raise ValueError("Please enter the last 4 digits of your mobile number or your email address.")
        return s


class HouseholdCreateRequest(BaseModel):
    household_no: str = Field(..., min_length=2, max_length=30, description="Unique household number (e.g. H-004)")
    head_name: str = Field(..., min_length=2, max_length=100, description="Head of household full name")
    purok: str = Field(..., description="Purok 1 through Purok 10 (e.g. 'Purok 4, Brgy. Bayog' or '4')")

    @field_validator("household_no")
    @classmethod
    def clean_hno(cls, v: str) -> str:
        s = v.replace("\x00", "").strip().upper()
        if len(s) < 2:
            raise ValueError("Household number is required.")
        return s

    @field_validator("head_name")
    @classmethod
    def clean_head(cls, v: str) -> str:
        s = clean_person_name(v)
        if not is_valid_person_name(s):
            raise ValueError(
                "Head of household name must contain at least 2 letters and only valid name characters."
            )
        return s

    @field_validator("purok")
    @classmethod
    def validate_purok(cls, v: str) -> str:
        norm = normalize_purok_address(v)
        m = re.match(r"^Purok (\d{1,2}), Brgy\. Bayog$", norm)
        if not m or not (1 <= int(m.group(1)) <= 10):
            raise ValueError("Purok must be between Purok 1 and Purok 10, Brgy. Bayog.")
        return norm
