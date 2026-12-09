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


@router.get("", response_model=SalaryAccountResponse)
def get_salary_account(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SalaryAccountResponse:
    return salary_account_service.get_salary_account(db, user=current_user)
