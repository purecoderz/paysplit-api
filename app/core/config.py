from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str = Field(repr=False)
    SECRET_KEY: str = Field(repr=False)
    KYC_HASH_KEY: str = Field(repr=False)
    ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    EMAIL_VERIFICATION_EXPIRE_MINUTES: int = 60
    PASSWORD_RESET_EXPIRE_MINUTES: int = 30

    RESEND_API_KEY: str = Field(default="", repr=False)
    EMAIL_FROM: str = "PaySplit <noreply@example.com>"
    CORS_ORIGINS: str = "*"

    DOJAH_BASE_URL: str = "https://sandbox.dojah.io"
    DOJAH_APP_ID: str = ""
    DOJAH_SECRET_KEY: str = Field(default="", repr=False)

    PAYSTACK_BASE_URL: str = "https://api.paystack.co"
    PAYSTACK_SECRET_KEY: str = Field(default="", repr=False)
    PAYSTACK_WEBHOOK_SECRET: str = Field(default="", repr=False)
    PAYSTACK_PREFERRED_BANK: str = "test-bank"
    PAYSTACK_ALLOW_SANDBOX_DVA_FALLBACK: bool = False
    PAYSTACK_ALLOW_SANDBOX_TRANSFER_FALLBACK: bool = False

    TRANSFER_MAX_RETRIES: int = 3
    TRANSFER_RETRY_BASE_SECONDS: int = 30
    TRANSFER_STALE_PENDING_SECONDS: int = 300
    SCHEDULER_ENABLED: bool = True
    RECONCILIATION_INTERVAL_SECONDS: int = 60

    ADMIN_EMAIL: str = ""
    ADMIN_PASSWORD: str = Field(default="", repr=False)
    ADMIN_FIRST_NAME: str = "PaySplit"
    ADMIN_LAST_NAME: str = "Admin"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("SECRET_KEY", "KYC_HASH_KEY")
    @classmethod
    def _validate_hmac_key_length(cls, value: str, info) -> str:
        if len(value.encode("utf-8")) < 32:
            raise ValueError(
                f"{info.field_name} must be at least 32 bytes long (e.g. `openssl rand -hex 32`)."
            )
        return value

    @property
    def cors_origins_list(self) -> list[str]:
        raw = self.CORS_ORIGINS.strip()
        if not raw or raw == "*":
            return ["*"]
        return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]


settings = Settings()
