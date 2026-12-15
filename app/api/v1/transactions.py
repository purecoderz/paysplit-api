from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response

from app.api.deps import DbSession, VerifiedEmailUser
from app.schemas.reporting import (
    TransactionItemResponse,
    TransactionListResponse,
    TransactionReceiptResponse,
    TransactionStatus,
    TransactionType,
)
from app.services.reporting import (
    generate_statement,
    get_transaction_detail,
    get_transaction_receipt,
    list_transactions,
    render_receipt_pdf,
)

router = APIRouter(tags=["Transactions & Statements"])


@router.get(
    "/transactions",
    response_model=TransactionListResponse,
    summary="List transaction history",
    description="Returns paginated, filterable ledger-backed transaction history with masked counterparty account numbers.",
    response_description="Paginated transaction list",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def read_transactions(
    current_user: VerifiedEmailUser,
    db: DbSession,
    type: TransactionType | None = Query(default=None),
    status: TransactionStatus | None = Query(default=None),
    wallet_id: UUID | None = Query(default=None),
    beneficiary_id: UUID | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    search: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> TransactionListResponse:
    return list_transactions(
        db,
        current_user,
        tx_type=type,
        tx_status=status,
        wallet_id=wallet_id,
        beneficiary_id=beneficiary_id,
        date_from=date_from,
        date_to=date_to,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/transactions/{transaction_id}",
    response_model=TransactionItemResponse,
    summary="Get transaction details",
    description="Returns details for a single transaction owned by the customer.",
    response_description="Transaction details",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Transaction not found"},
    },
)
def read_transaction_detail(
    transaction_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> TransactionItemResponse:
    return get_transaction_detail(db, current_user, transaction_id)


@router.get(
    "/transactions/{transaction_id}/receipt",
    response_model=TransactionReceiptResponse,
    summary="Download completed transaction receipt (PDF or JSON)",
    description="Generates a receipt for a completed transaction as a pure-Python PDF 1.4 file (`format=pdf`) or structured JSON (`format=json`).",
    response_description="Completed transaction receipt returned as PDF or JSON",
    responses={
        200: {
            "description": "Completed transaction receipt returned as PDF or JSON",
            "content": {
                "application/pdf": {},
                "application/json": {},
            },
        },
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Transaction not found"},
        409: {"description": "Receipts are only available for completed transactions"},
    },
)
def download_transaction_receipt(
    transaction_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
    format: Literal["pdf", "json"] = Query(default="pdf"),
):
    receipt = get_transaction_receipt(db, current_user, transaction_id)
    if format == "json":
        return receipt
    pdf_bytes = render_receipt_pdf(receipt)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{receipt.receipt_number}.pdf"'
        },
    )


@router.get(
    "/statements",
    summary="Download ledger-reconciled account statement (CSV or PDF)",
    description="Generates a date-bounded (`date_from`..`date_to`) account statement reconciled against ledger-derived opening and closing balances.",
    response_description="Ledger-reconciled account statement returned as CSV or PDF",
    responses={
        200: {
            "description": "Ledger-reconciled account statement returned as CSV or PDF",
            "content": {
                "text/csv": {},
                "application/pdf": {},
            },
        },
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        422: {"description": "Invalid date range (e.g. `date_from > date_to` or exceeds maximum window)"},
    },
)
def download_statement(
    current_user: VerifiedEmailUser,
    db: DbSession,
    date_from: date = Query(...),
    date_to: date = Query(...),
    format: Literal["csv", "pdf"] = Query(default="csv"),
) -> Response:
    payload, media_type, filename = generate_statement(
        db,
        current_user,
        date_from=date_from,
        date_to=date_to,
        fmt=format,
    )
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
