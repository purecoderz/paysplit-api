from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, status

from app.api.deps import (
    AdminUser,
    DbSession,
    PaymentProviderDep,
)
from app.core.rate_limit import rate_limit
from app.schemas.admin import (
    AdminOverviewResponse,
    AdminPayInCreateRequest,
    AdminPayInRunListResponse,
    AdminPayInRunResponse,
    AdminProfileResponse,
    AdminProfileUpdateRequest,
    AdminReconciliationResponse,
    AdminReconciliationRunResponse,
    AdminSalaryTransactionListResponse,
    AdminUserDetailResponse,
    AdminUserListResponse,
)
from app.schemas.auth import (
    LoginRequest,
    TokenResponse,
)
from app.services.admin import (
    create_admin_test_payin,
    get_admin_overview,
    get_admin_reconciliation,
    get_admin_user_detail,
    list_admin_payin_runs,
    list_admin_salary_transactions,
    list_admin_users,
    login_admin,
    run_admin_reconciliation,
    update_admin_profile,
)
from app.services.audit import get_client_ip

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit("admin_login", max_requests=10, window_seconds=60))],
)
def admin_login(
    payload: LoginRequest,
    request: Request,
    db: DbSession,
) -> TokenResponse:
    return login_admin(db, payload=payload, ip_address=get_client_ip(request))


@router.get("/me", response_model=AdminProfileResponse)
def admin_me(admin: AdminUser) -> AdminProfileResponse:
    return AdminProfileResponse.model_validate(admin)


@router.patch("/me", response_model=AdminProfileResponse)
def admin_update_me(
    payload: AdminProfileUpdateRequest,
    request: Request,
    admin: AdminUser,
    db: DbSession,
) -> AdminProfileResponse:
    updated = update_admin_profile(
        db, admin=admin, payload=payload, ip_address=get_client_ip(request)
    )
    return AdminProfileResponse.model_validate(updated)


@router.get("/overview", response_model=AdminOverviewResponse)
def admin_overview(
    _admin: AdminUser,
    db: DbSession,
) -> AdminOverviewResponse:
    return get_admin_overview(db)


@router.get("/users", response_model=AdminUserListResponse)
def admin_list_users(
    _admin: AdminUser,
    db: DbSession,
    q: str | None = Query(default=None, max_length=100),
    kyc_status: str | None = Query(default=None, max_length=30),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> AdminUserListResponse:
    return list_admin_users(
        db, q=q, kyc_status=kyc_status, limit=limit, offset=offset
    )


@router.get("/users/{user_id}", response_model=AdminUserDetailResponse)
def admin_get_user_detail(
    user_id: UUID,
    _admin: AdminUser,
    db: DbSession,
) -> AdminUserDetailResponse:
    return get_admin_user_detail(db, user_id=user_id)


@router.get(
    "/salary-transactions", response_model=AdminSalaryTransactionListResponse
)
def admin_list_salary_transactions(
    _admin: AdminUser,
    db: DbSession,
    user_id: UUID | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status", max_length=20),
    is_admin_test: bool | None = Query(default=None),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> AdminSalaryTransactionListResponse:
    return list_admin_salary_transactions(
        db,
        user_id=user_id,
        status_filter=status_filter,
        is_admin_test=is_admin_test,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/pay-ins",
    response_model=AdminPayInRunResponse,
    status_code=status.HTTP_201_CREATED,
)
def admin_create_payin(
    payload: AdminPayInCreateRequest,
    request: Request,
    admin: AdminUser,
    db: DbSession,
    payment_provider: PaymentProviderDep,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=128)
    ] = None,
) -> AdminPayInRunResponse:
    return create_admin_test_payin(
        db,
        admin=admin,
        payload=payload,
        payment_provider=payment_provider,
        idempotency_key=idempotency_key,
        ip_address=get_client_ip(request),
    )


@router.get("/pay-ins", response_model=AdminPayInRunListResponse)
def admin_list_payin_runs(
    _admin: AdminUser,
    db: DbSession,
    user_id: UUID | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> AdminPayInRunListResponse:
    return list_admin_payin_runs(db, user_id=user_id, limit=limit, offset=offset)


@router.get("/reconciliation", response_model=AdminReconciliationResponse)
def admin_get_reconciliation(
    _admin: AdminUser,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=200),
) -> AdminReconciliationResponse:
    return get_admin_reconciliation(db, limit=limit)


@router.post("/reconciliation/run", response_model=AdminReconciliationRunResponse)
def admin_run_reconciliation(
    request: Request,
    admin: AdminUser,
    db: DbSession,
    payment_provider: PaymentProviderDep,
) -> AdminReconciliationRunResponse:
    return run_admin_reconciliation(
        db,
        admin=admin,
        payment_provider=payment_provider,
        ip_address=get_client_ip(request),
    )
