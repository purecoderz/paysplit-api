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


@router.get("/transactions", response_model=TransactionListResponse)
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


@router.get("/transactions/{transaction_id}", response_model=TransactionItemResponse)
def read_transaction_detail(
    transaction_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> TransactionItemResponse:
    return get_transaction_detail(db, current_user, transaction_id)


@router.get(
    "/transactions/{transaction_id}/receipt",
    response_model=TransactionReceiptResponse,
    responses={
        200: {
            "content": {
                "application/pdf": {},
                "application/json": {},
            }
        }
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
    responses={
        200: {
            "content": {
                "text/csv": {},
                "application/pdf": {},
            }
        }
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
