from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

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

NameStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]
OpaqueTokenStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
]
OtpCodeStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^\d{6}$"),
]

PASSWORD_POLICY_DESCRIPTION = (
    "8–128 characters with at least one uppercase letter, one lowercase letter, and one digit."
)


def validate_password_strength(password: str) -> str:
    if not any(ch.isupper() for ch in password):
        raise ValueError("Password must include at least one uppercase letter.")
    if not any(ch.islower() for ch in password):
        raise ValueError("Password must include at least one lowercase letter.")
    if not any(ch.isdigit() for ch in password):
        raise ValueError("Password must include at least one digit.")
    return password


class _NormalizedEmailModel(BaseModel):
    email: EmailStr

    @field_validator("email", mode="after")
    @classmethod
    def _lowercase_email(cls, value: EmailStr) -> str:
        return str(value).strip().lower()


class RegisterRequest(_NormalizedEmailModel):
    first_name: NameStr
    last_name: NameStr
    password: str = Field(
        min_length=8, max_length=128, description=PASSWORD_POLICY_DESCRIPTION
    )
    confirm_password: str = Field(min_length=8, max_length=128)

    @field_validator("password", mode="after")
    @classmethod
    def _check_strength(cls, value: str) -> str:
        return validate_password_strength(value)

    @model_validator(mode="after")
    def _check_passwords_match(self) -> Self:
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm_password do not match.")
        return self


class VerifyEmailRequest(_NormalizedEmailModel):
    code: OtpCodeStr = Field(description="6-digit verification code sent via email.")


class ResendVerificationRequest(_NormalizedEmailModel):
    pass


class LoginRequest(_NormalizedEmailModel):
    password: str = Field(min_length=1, max_length=128)


class RefreshTokenRequest(BaseModel):
    refresh_token: OpaqueTokenStr


class LogoutRequest(BaseModel):
    refresh_token: OpaqueTokenStr


class ForgotPasswordRequest(_NormalizedEmailModel):
    pass


class ResetPasswordRequest(_NormalizedEmailModel):
    code: OtpCodeStr = Field(description="6-digit password reset code sent via email.")
    password: str = Field(
        min_length=8, max_length=128, description=PASSWORD_POLICY_DESCRIPTION
    )
    confirm_password: str = Field(min_length=8, max_length=128)

    @field_validator("password", mode="after")
    @classmethod
    def _check_strength(cls, value: str) -> str:
        return validate_password_strength(value)

    @model_validator(mode="after")
    def _check_passwords_match(self) -> Self:
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm_password do not match.")
        return self


class AuthUserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    first_name: str
    last_name: str
    role: UserRole
    is_email_verified: bool
    is_kyc_verified: bool
    kyc_status: KycStatus
    kyc_tier: int
    country: str | None
    currency: str
    expected_salary_day: int | None
    created_at: datetime


class RegisterResponse(BaseModel):
    message: str
    user: AuthUserResponse


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Access token lifetime in seconds.")
    user: AuthUserResponse


class MessageResponse(BaseModel):
    message: str
