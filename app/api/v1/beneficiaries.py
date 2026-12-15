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


@router.post(
    "/resolve-account",
    response_model=ResolveAccountResponse,
    summary="Resolve bank account holder name",
    description="Verifies a 10-digit bank account number against the payment provider and returns the resolved account holder name.",
    response_description="Bank account resolved",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        422: {"description": "Invalid or unresolvable bank account number"},
        502: {"description": "Upstream payment provider returned a non-retryable error"},
        503: {"description": "Payment provider temporarily unavailable (retryable)"},
    },
)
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
    summary="Create an external transfer beneficiary",
    description="Saves an external bank recipient. Account numbers are always masked in API responses (`******6789`). Creating a beneficiary never triggers a transfer.",
    response_description="Beneficiary created",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        409: {"description": "A beneficiary with this bank and account number already exists"},
    },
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


@router.get(
    "",
    response_model=list[BeneficiaryResponse],
    summary="List customer beneficiaries",
    description="Lists all active beneficiaries owned by the customer with masked account numbers.",
    response_description="List of beneficiaries",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def list_beneficiaries(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> list[BeneficiaryResponse]:
    return beneficiary_service.list_beneficiaries(db, user=current_user)


@router.get(
    "/{beneficiary_id}",
    response_model=BeneficiaryDetailResponse,
    summary="Get beneficiary details",
    description="Returns a single beneficiary with masked account number and any linked split rule.",
    response_description="Beneficiary details",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Beneficiary not found"},
    },
)
def get_beneficiary(
    beneficiary_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> BeneficiaryDetailResponse:
    return beneficiary_service.get_beneficiary(
        db, user=current_user, beneficiary_id=beneficiary_id
    )


@router.patch(
    "/{beneficiary_id}",
    response_model=BeneficiaryDetailResponse,
    summary="Update beneficiary",
    description="Partially updates a beneficiary's name, category, bank details, or transfer narration.",
    response_description="Beneficiary updated",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Beneficiary not found"},
        409: {"description": "A beneficiary with this bank and account number already exists"},
    },
)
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


@router.delete(
    "/{beneficiary_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Soft-delete beneficiary",
    description="Soft-deletes a beneficiary only if no non-deleted split rule points to it.",
    response_description="Beneficiary deleted",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Beneficiary not found"},
        409: {"description": "Beneficiary is referenced by a non-deleted split rule"},
    },
)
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
