import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy.orm import Session

from app.api.deps import (
    KycApprovedUser,
    VerifiedEmailUser,
    get_client_ip,
    get_payment_provider,
)
from app.core.database import get_db
from app.ports.payments import PaymentProvider
from app.schemas.split import (
    SplitExecutionListResponse,
    SplitExecutionResponse,
    SplitExecutionSummaryResponse,
    SplitPreviewResponse,
)
from app.services.split_engine import (
    execute_manual_split,
    get_split_execution,
    list_split_executions,
    preview_manual_split,
)
from app.services.transfers import dispatch_pending_transfers_for_execution

router = APIRouter(prefix="/splits", tags=["Splits"])


@router.post(
    "/run-now/preview",
    response_model=SplitPreviewResponse,
)
def run_now_preview_route(
    current_user: KycApprovedUser,
    db: Session = Depends(get_db),
):
    return preview_manual_split(db, user=current_user)


@router.post(
    "/run-now",
    response_model=SplitExecutionResponse,
    status_code=status.HTTP_201_CREATED,
)
def run_now_execute_route(
    request: Request,
    current_user: KycApprovedUser,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    payment_provider: PaymentProvider = Depends(get_payment_provider),
):
    ip_address = get_client_ip(request)
    execution = execute_manual_split(
        db,
        user=current_user,
        idempotency_key=idempotency_key,
        ip_address=ip_address,
    )
    dispatch_pending_transfers_for_execution(
        db,
        execution_id=execution.id,
        payment_provider=payment_provider,
        ip_address=ip_address,
    )
    return get_split_execution(db, user=current_user, execution_id=execution.id)


@router.get("", response_model=SplitExecutionListResponse)
def list_splits_route(
    current_user: VerifiedEmailUser,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    items, total = list_split_executions(
        db, user=current_user, limit=limit, offset=offset
    )
    return SplitExecutionListResponse(
        items=[SplitExecutionSummaryResponse.model_validate(i) for i in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{execution_id}", response_model=SplitExecutionResponse)
def get_split_route(
    execution_id: uuid.UUID,
    current_user: VerifiedEmailUser,
    db: Session = Depends(get_db),
):
    return get_split_execution(db, user=current_user, execution_id=execution_id)
