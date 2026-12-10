from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class TransactionType(StrEnum):
    SALARY_INFLOW = "salary_inflow"
    WALLET_ALLOCATION = "wallet_allocation"
    BENEFICIARY_TRANSFER = "beneficiary_transfer"
    TRANSFER_SETTLEMENT = "transfer_settlement"
    TRANSFER_REVERSAL = "transfer_reversal"


class TransactionStatus(StrEnum):
    COMPLETED = "completed"
    PENDING = "pending"
    RETRYING = "retrying"
    FAILED = "failed"
    REVERSED = "reversed"


class TransactionItemResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    reference: str
    type: TransactionType
    status: TransactionStatus
    direction: str  # credit | debit | neutral
    amount_minor: int
    amount_formatted: str
    currency: str
    description: str
    source_label: str
    destination_label: str
    counterparty_masked: str | None = None
    wallet_id: UUID | None = None
    beneficiary_id: UUID | None = None
    split_execution_id: UUID | None = None
    provider: str | None = None
    provider_reference: str | None = None
    failure_reason: str | None = None
    created_at: datetime


class TransactionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TransactionItemResponse]
    total: int
    limit: int
    offset: int


class TransactionReceiptResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_number: str
    transaction_id: UUID
    reference: str
    type: TransactionType
    status: TransactionStatus
    amount_minor: int
    amount_formatted: str
    currency: str
    description: str
    source_label: str
    destination_label: str
    counterparty_masked: str | None = None
    provider: str | None = None
    provider_reference: str | None = None
    account_holder_name: str
    completed_at: datetime
    issued_at: datetime


class DashboardSalaryAccountSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    bank_name: str
    account_name: str
    account_number_masked: str
    currency: str
    status: str


class DashboardWalletSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    category: str
    balance_minor: int
    target_minor: int | None
    target_progress_pct: int | None


class DashboardSplitSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    reference: str
    pay_cycle: str
    trigger_type: str
    source_amount_minor: int
    total_wallet_allocated_minor: int
    total_beneficiary_allocated_minor: int
    remaining_amount_minor: int
    status: str
    created_at: datetime


class DashboardResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: str
    confirmed_salary_received_minor: int
    total_allocated_minor: int
    total_wallet_balance_minor: int
    remaining_collection_balance_minor: int
    pending_in_transit_minor: int
    salary_account: DashboardSalaryAccountSummary | None
    expected_salary_day: int | None
    next_expected_salary_date: date | None
    kyc_status: str
    is_email_verified: bool
    can_run_now: bool
    onboarding_prompts: list[str]
    wallets: list[DashboardWalletSummary]
    recent_splits: list[DashboardSplitSummary]
    recent_transactions: list[TransactionItemResponse]
