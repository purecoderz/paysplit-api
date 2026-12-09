from datetime import datetime
import uuid

from pydantic import BaseModel, ConfigDict

from app.models.split_execution import (
    SplitAllocationStatus,
    SplitDestinationType,
    SplitExecutionStatus,
    SplitTriggerType,
)
from app.models.split_rule import SplitRuleMethod


class SplitAllocationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    split_rule_id: uuid.UUID
    destination_type: SplitDestinationType
    wallet_id: uuid.UUID | None
    beneficiary_id: uuid.UUID | None
    rule_name_snapshot: str
    destination_name_snapshot: str
    priority_snapshot: int
    allocation_method_snapshot: SplitRuleMethod
    allocation_value_snapshot: int
    requested_amount_minor: int
    available_before_minor: int
    allocated_amount_minor: int
    status: SplitAllocationStatus
    skip_or_fail_reason: str | None
    journal_entry_id: uuid.UUID | None
    created_at: datetime


class SplitExecutionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reference: str
    salary_inflow_id: uuid.UUID | None
    pay_cycle: str
    currency: str
    trigger_type: SplitTriggerType
    source_amount_minor: int
    total_wallet_allocated_minor: int
    total_beneficiary_allocated_minor: int
    remaining_amount_minor: int
    status: SplitExecutionStatus
    started_at: datetime
    completed_at: datetime | None
    created_at: datetime
    allocations: list[SplitAllocationResponse]


class SplitExecutionSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reference: str
    salary_inflow_id: uuid.UUID | None
    pay_cycle: str
    currency: str
    trigger_type: SplitTriggerType
    source_amount_minor: int
    total_wallet_allocated_minor: int
    total_beneficiary_allocated_minor: int
    remaining_amount_minor: int
    status: SplitExecutionStatus
    started_at: datetime
    completed_at: datetime | None
    created_at: datetime


class SplitExecutionListResponse(BaseModel):
    items: list[SplitExecutionSummaryResponse]
    total: int
    limit: int
    offset: int


class SplitPreviewItemResponse(BaseModel):
    split_rule_id: uuid.UUID
    destination_type: SplitDestinationType
    wallet_id: uuid.UUID | None
    beneficiary_id: uuid.UUID | None
    rule_name: str
    destination_name: str
    priority: int
    allocation_method: SplitRuleMethod
    allocation_value: int
    requested_amount_minor: int
    available_before_minor: int
    expected_allocated_minor: int
    expected_status: SplitAllocationStatus
    skip_reason: str | None


class SplitPreviewResponse(BaseModel):
    can_execute: bool
    reason: str | None = None
    currency: str
    source_amount_minor: int
    expected_wallet_allocated_minor: int
    expected_beneficiary_allocated_minor: int
    expected_remaining_minor: int
    expected_status: SplitExecutionStatus | None = None
    items: list[SplitPreviewItemResponse]
