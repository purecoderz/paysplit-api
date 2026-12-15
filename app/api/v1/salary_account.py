from fastapi import APIRouter, Request, status

from app.api.deps import (
    DbSession,
    KycApprovedUser,
    PaymentProviderDep,
    VerifiedEmailUser,
)
from app.schemas.salary_account import SalaryAccountResponse
from app.services import salary_account as salary_account_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/salary-account", tags=["Salary Account"])


@router.post(
    "/provision",
    response_model=SalaryAccountResponse,
    status_code=status.HTTP_200_OK,
    summary="Provision dedicated virtual salary account (DVA)",
    description="Provisions (or returns existing) dedicated virtual bank account via the payment provider and creates the customer's `user_salary` ledger collection account. Requires approved KYC.",
    response_description="Dedicated salary account provisioned",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification and KYC approval required"},
        502: {"description": "Upstream payment provider returned a non-retryable error"},
        503: {"description": "Payment provider temporarily unavailable (retryable)"},
    },
)
def provision_salary_account(
    request: Request,
    current_user: KycApprovedUser,
    db: DbSession,
    payment_provider: PaymentProviderDep,
) -> SalaryAccountResponse:
    return salary_account_service.provision_salary_account(
        db,
        user=current_user,
        payment_provider=payment_provider,
        ip_address=get_client_ip(request),
    )


@router.get(
    "",
    response_model=SalaryAccountResponse,
    summary="Get provisioned salary account",
    description="Returns the customer's dedicated virtual salary account details and ledger-derived collection balance.",
    response_description="Salary account details",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Dedicated salary account has not been provisioned yet"},
    },
)
def get_salary_account(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SalaryAccountResponse:
    return salary_account_service.get_salary_account(db, user=current_user)
