from uuid import UUID

from fastapi import APIRouter, Request, Response, status

from app.api.deps import DbSession, PaymentProviderDep, VerifiedEmailUser
from app.schemas.beneficiary import (
    BeneficiaryCreate,
    BeneficiaryDetailResponse,
    BeneficiaryResponse,
    BeneficiaryUpdate,
)
from app.schemas.salary_account import ResolveAccountRequest, ResolveAccountResponse
from app.services import beneficiary as beneficiary_service
from app.services import salary_account as salary_account_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/beneficiaries", tags=["Beneficiaries"])


@router.post("/resolve-account", response_model=ResolveAccountResponse)
def resolve_beneficiary_account(
    payload: ResolveAccountRequest,
    _current_user: VerifiedEmailUser,
    payment_provider: PaymentProviderDep,
) -> ResolveAccountResponse:
    return salary_account_service.resolve_bank_account(
        payment_provider=payment_provider, payload=payload
    )


@router.post(
    "",
    response_model=BeneficiaryResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_beneficiary(
    payload: BeneficiaryCreate,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> BeneficiaryResponse:
    return beneficiary_service.create_beneficiary(
        db,
        user=current_user,
        payload=payload,
        ip_address=get_client_ip(request),
    )


@router.get("", response_model=list[BeneficiaryResponse])
def list_beneficiaries(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> list[BeneficiaryResponse]:
    return beneficiary_service.list_beneficiaries(db, user=current_user)


@router.get("/{beneficiary_id}", response_model=BeneficiaryDetailResponse)
def get_beneficiary(
    beneficiary_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> BeneficiaryDetailResponse:
    return beneficiary_service.get_beneficiary(
        db, user=current_user, beneficiary_id=beneficiary_id
    )


@router.patch("/{beneficiary_id}", response_model=BeneficiaryDetailResponse)
def update_beneficiary(
    beneficiary_id: UUID,
    payload: BeneficiaryUpdate,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> BeneficiaryDetailResponse:
    return beneficiary_service.update_beneficiary(
        db,
        user=current_user,
        beneficiary_id=beneficiary_id,
        payload=payload,
        ip_address=get_client_ip(request),
    )


@router.delete("/{beneficiary_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_beneficiary(
    beneficiary_id: UUID,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> Response:
    beneficiary_service.delete_beneficiary(
        db,
        user=current_user,
        beneficiary_id=beneficiary_id,
        ip_address=get_client_ip(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
