from fastapi import APIRouter

from app.api.deps import DbSession, VerifiedEmailUser
from app.schemas.reporting import DashboardResponse
from app.services.reporting import get_dashboard

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


@router.get("", response_model=DashboardResponse)
def read_dashboard(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> DashboardResponse:
    return get_dashboard(db, current_user)
