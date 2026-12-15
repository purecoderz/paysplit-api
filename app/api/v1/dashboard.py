from fastapi import APIRouter

from app.api.deps import DbSession, VerifiedEmailUser
from app.schemas.reporting import DashboardResponse
from app.services.reporting import get_dashboard

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


@router.get(
    "",
    response_model=DashboardResponse,
    summary="Get customer financial dashboard",
    description="Returns ledger-derived confirmed salary received, successful allocations, wallet balances, remaining collection balance, in-transit transfers, recent splits, and recent transactions (never double-counting internal allocations as income).",
    response_description="Customer dashboard summary",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def read_dashboard(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> DashboardResponse:
    return get_dashboard(db, current_user)
