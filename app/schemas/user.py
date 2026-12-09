import re
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.models.user import KycStatus, UserRole
from app.schemas.auth import NameStr

SUPPORTED_COUNTRIES: frozenset[str] = frozenset({"NG"})

COUNTRY_CURRENCY_DEFAULTS: dict[str, str] = {
    "NG": "NGN",
    "GH": "GHS",
    "KE": "KES",
    "ZA": "ZAR",
    "GB": "GBP",
    "US": "USD",
    "CA": "CAD",
}

_PHONE_CLEAN_RE = re.compile(r"[\s\-\(\)]")
_NG_E164_RE = re.compile(r"^\+234[789][01]\d{8}$")
_US_CA_E164_RE = re.compile(r"^\+1[2-9]\d{9}$")
_GB_E164_RE = re.compile(r"^\+447\d{9}$")
_GH_E164_RE = re.compile(r"^\+233[235]\d{8}$")
_KE_E164_RE = re.compile(r"^\+254[17]\d{8}$")
_GENERIC_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")

CountryCodeStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{2}$"),
]


def validate_supported_country(country: str) -> str:
    code = country.strip().upper()
    if code not in SUPPORTED_COUNTRIES:
        supported = ", ".join(sorted(SUPPORTED_COUNTRIES))
        raise ValueError(
            f"Country '{code}' is not supported yet. Supported countries: {supported}."
        )
    return code


def normalize_and_validate_phone(country: str, raw_phone: str) -> str:
    cleaned = _PHONE_CLEAN_RE.sub("", raw_phone.strip())
    if not cleaned:
        raise ValueError("Phone number is required.")

    country = country.upper()
    if country == "NG":
        if cleaned.startswith("0") and len(cleaned) == 11:
            cleaned = "+234" + cleaned[1:]
        elif cleaned.startswith("234") and len(cleaned) == 13:
            cleaned = "+" + cleaned
        if not _NG_E164_RE.match(cleaned):
            raise ValueError(
                "Invalid Nigerian phone number. Expected e.g. 08012345678 or +2348012345678."
            )
        return cleaned

    if country in {"US", "CA"}:
        if len(cleaned) == 10 and cleaned.isdigit():
            cleaned = "+1" + cleaned
        elif cleaned.startswith("1") and len(cleaned) == 11 and cleaned.isdigit():
            cleaned = "+" + cleaned
        if not _US_CA_E164_RE.match(cleaned):
            raise ValueError(f"Invalid {country} phone number. Expected +1XXXXXXXXXX.")
        return cleaned

    if country == "GB":
        if cleaned.startswith("07") and len(cleaned) == 11 and cleaned.isdigit():
            cleaned = "+44" + cleaned[1:]
        elif cleaned.startswith("447") and len(cleaned) == 12 and cleaned.isdigit():
            cleaned = "+" + cleaned
        if not _GB_E164_RE.match(cleaned):
            raise ValueError("Invalid UK mobile number. Expected 07XXXXXXXXX or +447XXXXXXXXX.")
        return cleaned

    if country == "GH":
        if cleaned.startswith("0") and len(cleaned) == 10 and cleaned.isdigit():
            cleaned = "+233" + cleaned[1:]
        if not _GH_E164_RE.match(cleaned):
            raise ValueError("Invalid Ghanaian phone number. Expected +233XXXXXXXXX.")
        return cleaned

    if country == "KE":
        if cleaned.startswith("0") and len(cleaned) == 10 and cleaned.isdigit():
            cleaned = "+254" + cleaned[1:]
        if not _KE_E164_RE.match(cleaned):
            raise ValueError("Invalid Kenyan phone number. Expected +254XXXXXXXXX.")
        return cleaned

    if not _GENERIC_E164_RE.match(cleaned):
        raise ValueError(
            "Phone number must be in international E.164 format (e.g. +4915123456789)."
        )
    return cleaned


def validate_timezone_name(value: str) -> str:
    tz = value.strip()
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        raise ValueError(f"Invalid IANA timezone: '{tz}'.") from None
    return tz


class ProfileSetupRequest(BaseModel):
    country: CountryCodeStr
    phone_number: str = Field(min_length=7, max_length=25)
    first_name: NameStr | None = None
    last_name: NameStr | None = None
    timezone: str | None = Field(default=None, max_length=64)
    expected_salary_day: int | None = Field(default=None, ge=1, le=31)

    @field_validator("country")
    @classmethod
    def _check_supported_country(cls, value: str) -> str:
        return validate_supported_country(value)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_timezone_name(value)

    @model_validator(mode="after")
    def _validate_phone_for_country(self) -> Self:
        self.phone_number = normalize_and_validate_phone(
            self.country, self.phone_number
        )
        return self


class ProfileUpdateRequest(BaseModel):
    first_name: NameStr | None = None
    last_name: NameStr | None = None
    country: CountryCodeStr | None = None
    phone_number: str | None = Field(default=None, min_length=7, max_length=25)
    timezone: str | None = Field(default=None, max_length=64)
    expected_salary_day: int | None = Field(default=None, ge=1, le=31)

    @field_validator("country")
    @classmethod
    def _check_supported_country(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_supported_country(value)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_timezone_name(value)


class OnboardingNextStep(StrEnum):
    VERIFY_EMAIL = "verify_email"
    COMPLETE_PROFILE = "complete_profile"
    COMPLETE_KYC = "complete_kyc"
    SET_EXPECTED_SALARY_DAY = "set_expected_salary_day"
    NONE = "none"


class SalaryDayRequest(BaseModel):
    expected_salary_day: int = Field(ge=1, le=31)


class TierLimitsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tier: int
    can_disburse: bool
    max_single_transfer_minor: int
    max_daily_disbursement_minor: int
    max_monthly_disbursement_minor: int
    max_wallet_balance_minor: int


class UserProfileResponse(BaseModel):
    id: UUID
    email: EmailStr
    first_name: str
    last_name: str
    role: UserRole
    country: str | None
    phone_number: str | None
    currency: str
    timezone: str
    expected_salary_day: int | None
    next_expected_salary_date: date | None
    next_expected_split_date: date | None
    is_email_verified: bool
    is_profile_complete: bool
    is_kyc_verified: bool
    kyc_status: KycStatus
    kyc_tier: int
    next_onboarding_step: OnboardingNextStep
    limits: TierLimitsResponse
    created_at: datetime
    updated_at: datetime
