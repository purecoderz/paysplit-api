from contextlib import asynccontextmanager
import logging

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.v1.admin import router as admin_router
from app.api.v1.auth import router as auth_router
from app.api.v1.banks import router as banks_router
from app.api.v1.beneficiaries import router as beneficiaries_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.kyc import router as kyc_router
from app.api.v1.salary_account import router as salary_account_router
from app.api.v1.split_rules import router as split_rules_router
from app.api.v1.splits import router as splits_router
from app.api.v1.transactions import router as transactions_router
from app.api.v1.users import router as users_router
from app.api.v1.wallets import router as wallets_router
from app.api.v1.webhooks import router as webhooks_router
from app.core.config import settings
from app.core.database import get_db
from app.services.scheduler import start_scheduler, stop_scheduler

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    start_scheduler()
    try:
        yield
    finally:
        stop_scheduler()


OPENAPI_TAGS = [
    {"name": "Health", "description": "Service and PostgreSQL readiness probe."},
    {"name": "Auth", "description": "Registration, 6-digit OTP verification, JWT login, single-use refresh rotation, and password reset."},
    {"name": "Users & Profile", "description": "Customer profile onboarding, expected salary schedule, and KYC tier limits."},
    {"name": "KYC", "description": "Regional Nigerian BVN/NIN verification and multipart selfie ML liveness."},
    {"name": "Salary Account", "description": "Dedicated Virtual Account (DVA) provisioning and collection balance."},
    {"name": "Banks", "description": "Supported bank directory via PaymentProvider."},
    {"name": "Wallets", "description": "Internal savings wallets with ledger-derived balances."},
    {"name": "Beneficiaries", "description": "Bank account resolution and external transfer recipients (account numbers masked)."},
    {"name": "Split Rules", "description": "Priority-ordered percentage and fixed salary allocation rules."},
    {"name": "Splits", "description": "Manual Run Now preview/execution and immutable split execution history."},
    {"name": "Dashboard", "description": "Ledger-derived financial overview separating income, allocations, wallets, remainder, and in-transit funds."},
    {"name": "Transactions & Statements", "description": "Paginated transaction history, PDF/JSON receipts, and ledger-reconciled CSV/PDF statements."},
    {"name": "Admin", "description": "Role-isolated admin metrics, user inspection, test pay-ins, and transfer reconciliation."},
    {"name": "Webhooks", "description": "HMAC-SHA512 verified, idempotent payment and transfer webhooks."},
]

app = FastAPI(
    title="PaySplit API",
    description=(
        "Automated salary-splitting backend built on an append-only PostgreSQL double-entry ledger. "
        "All monetary values use integer minor units (kobo) and percentages use integer basis points (`1..10000`)."
    ),
    version="0.1.0",
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
)

_cors_origins = settings.cors_origins_list
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next) -> Response:
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/api/v1/auth") or request.url.path.startswith(
        "/api/v1/admin/auth"
    ):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    sanitized = [
        {
            "type": err.get("type", "validation_error"),
            "loc": list(err.get("loc", ())),
            "msg": err.get("msg", "Invalid input."),
        }
        for err in exc.errors()
    ]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": sanitized},
    )


app.include_router(auth_router, prefix="/api/v1")
app.include_router(users_router, prefix="/api/v1")
app.include_router(kyc_router, prefix="/api/v1")
app.include_router(salary_account_router, prefix="/api/v1")
app.include_router(banks_router, prefix="/api/v1")
app.include_router(wallets_router, prefix="/api/v1")
app.include_router(beneficiaries_router, prefix="/api/v1")
app.include_router(split_rules_router, prefix="/api/v1")
app.include_router(splits_router, prefix="/api/v1")
app.include_router(dashboard_router, prefix="/api/v1")
app.include_router(transactions_router, prefix="/api/v1")
app.include_router(webhooks_router, prefix="/api/v1")
app.include_router(admin_router, prefix="/api/v1")


@app.get(
    "/health",
    tags=["Health"],
    summary="Service and database health check",
    description="Executes a live `SELECT 1` probe against PostgreSQL to verify database connectivity.",
    response_description="Service and database are healthy",
    responses={
        503: {"description": "Database is unreachable"},
    },
)
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.exception("Database health check failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "unavailable", "database": "disconnected"},
        )
    return {"status": "ok", "database": "connected"}
