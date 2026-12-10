from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.auth import validate_password_strength
from app.schemas.user import normalize_and_validate_phone


class AdminProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    first_name: str
    last_name: str
    phone_number: str | None
    role: str
    is_active: bool
    is_email_verified: bool
    created_at: datetime
    updated_at: datetime


class AdminProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone_number: str | None = Field(default=None, max_length=20)

    @field_validator("first_name", "last_name")
    @classmethod
    def strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Name cannot be blank.")
        return cleaned

    @field_validator("phone_number")
    @classmethod
    def check_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return normalize_and_validate_phone("NG", v)


class AdminChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def check_password_strength(cls, v: str) -> str:
        return validate_password_strength(v)


class AdminOverviewResponse(BaseModel):
    total_users: int
    verified_users: int
    unverified_users: int
    total_confirmed_salary_minor: int
    currency: str = "NGN"


class AdminUserSummary(BaseModel):
    id: UUID
    email_masked: str
    first_name: str
    last_name: str
    country: str | None
    kyc_status: str
    kyc_tier: int
    is_email_verified: bool
    is_active: bool
    has_active_salary_account: bool
    payin_eligible: bool
    payin_ineligibility_reason: str | None
    created_at: datetime


class AdminUserListResponse(BaseModel):
    items: list[AdminUserSummary]
    total: int
    limit: int
    offset: int


class AdminSalaryAccountSummary(BaseModel):
    id: UUID
    provider: str
    account_number_masked: str
    account_name: str
    bank_name: str
    bank_code: str
    currency: str
    status: str
    balance_minor: int
    created_at: datetime


class AdminWalletSummary(BaseModel):
    id: UUID
    name: str
    category: str
    target_minor: int | None
    currency: str
    balance_minor: int


class AdminBeneficiarySummary(BaseModel):
    id: UUID
    name: str
    category: str
    bank_name: str
    bank_code: str
    account_number_masked: str
    account_name: str | None
    currency: str


class AdminSplitRuleSummary(BaseModel):
    id: UUID
    name: str
    destination_type: str
    wallet_id: UUID | None
    beneficiary_id: UUID | None
    method: str
    fixed_amount_minor: int | None
    percentage_bps: int | None
    priority: int
    status: str


class AdminSplitExecutionSummary(BaseModel):
    id: UUID
    reference: str
    salary_inflow_id: UUID | None
    pay_cycle: str
    trigger_type: str
    source_amount_minor: int
    total_wallet_allocated_minor: int
    total_beneficiary_allocated_minor: int
    remaining_amount_minor: int
    status: str
    started_at: datetime
    completed_at: datetime | None


class AdminUserDetailResponse(BaseModel):
    user: AdminUserSummary
    salary_account: AdminSalaryAccountSummary | None
    wallets: list[AdminWalletSummary]
    beneficiaries: list[AdminBeneficiarySummary]
    split_rules: list[AdminSplitRuleSummary]
    recent_splits: list[AdminSplitExecutionSummary]


class AdminSalaryTransactionItem(BaseModel):
    id: UUID
    user_id: UUID
    salary_account_id: UUID
    provider: str
    provider_reference: str
    amount_minor: int
    allocated_amount_minor: int
    fee_minor: int
    currency: str
    pay_cycle: str
    status: str
    is_admin_test: bool
    confirmed_at: datetime
    created_at: datetime


class AdminSalaryTransactionListResponse(BaseModel):
    items: list[AdminSalaryTransactionItem]
    total: int
    limit: int
    offset: int


class AdminPayInPreviewResponse(BaseModel):
    user_id: UUID
    payin_eligible: bool
    payin_ineligibility_reason: str | None
    salary_account: AdminSalaryAccountSummary | None
    active_rules: list[AdminSplitRuleSummary]


class AdminPayInCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    amount_minor: int = Field(gt=0)
    currency: str = Field(default="NGN", min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, v: str) -> str:
        return v.strip().upper()


class AdminPayInRunResponse(BaseModel):
    id: UUID
    admin_user_id: UUID
    target_user_id: UUID
    salary_account_id: UUID
    amount_minor: int
    currency: str
    provider: str
    provider_reference: str
    idempotency_key: str | None
    salary_inflow_id: UUID | None
    split_execution_id: UUID | None
    status: str
    failure_reason: str | None
    created_at: datetime
    split_execution: AdminSplitExecutionSummary | None = None


class AdminPayInRunListResponse(BaseModel):
    items: list[AdminPayInRunResponse]
    total: int
    limit: int
    offset: int


class AdminReconciliationTransferItem(BaseModel):
    id: UUID
    user_id: UUID
    split_execution_id: UUID
    split_allocation_id: UUID
    beneficiary_id: UUID
    beneficiary_name: str
    beneficiary_account_masked: str
    bank_code: str
    amount_minor: int
    currency: str
    provider: str
    idempotency_key: str
    provider_transfer_code: str | None
    provider_reference: str | None
    status: str
    retry_count: int
    next_retry_at: datetime | None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime


class AdminReconciliationResponse(BaseModel):
    pending_count: int
    retrying_count: int
    failed_count: int
    reversed_count: int
    items: list[AdminReconciliationTransferItem]


class AdminReconciliationRunResponse(BaseModel):
    checked: int
    settled: int
    retried: int
    reversed: int
    still_pending: int
    errors: int
