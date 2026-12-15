from fastapi import APIRouter, Query

from app.api.deps import PaymentProviderDep, VerifiedEmailUser
from app.schemas.salary_account import BankResponse
from app.services import salary_account as salary_account_service

router = APIRouter(prefix="/banks", tags=["Banks"])


@router.get(
    "",
    response_model=list[BankResponse],
    summary="List supported banks",
    description="Fetches the directory of supported banks and bank codes from the payment provider.",
    response_description="List of supported banks",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        502: {"description": "Upstream payment provider returned a non-retryable error"},
        503: {"description": "Payment provider temporarily unavailable (retryable)"},
    },
)
def list_banks(
    _current_user: VerifiedEmailUser,
    payment_provider: PaymentProviderDep,
    country: str = Query(default="nigeria", min_length=2, max_length=40),
) -> list[BankResponse]:
    return salary_account_service.list_banks(
        payment_provider=payment_provider, country=country
    )
