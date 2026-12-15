from uuid import UUID

from fastapi import APIRouter, Request, Response, status

from app.api.deps import DbSession, VerifiedEmailUser
from app.schemas.wallet import WalletCreate, WalletResponse, WalletUpdate
from app.services import wallet as wallet_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/wallets", tags=["Wallets"])


@router.post(
    "",
    response_model=WalletResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an internal savings wallet",
    description="Creates a named savings wallet and provisions its dedicated `user_wallet` ledger account starting at `0` kobo.",
    response_description="Wallet created",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        409: {"description": "A wallet with this name already exists"},
    },
)
def create_wallet(
    payload: WalletCreate,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> WalletResponse:
    return wallet_service.create_wallet(
        db,
        user=current_user,
        payload=payload,
        ip_address=get_client_ip(request),
    )


@router.get(
    "",
    response_model=list[WalletResponse],
    summary="List customer wallets",
    description="Lists all active wallets owned by the customer with ledger-derived balances, target progress, and linked split rules.",
    response_description="List of wallets",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
def list_wallets(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> list[WalletResponse]:
    return wallet_service.list_wallets(db, user=current_user)


@router.get(
    "/{wallet_id}",
    response_model=WalletResponse,
    summary="Get wallet details",
    description="Returns a single wallet's ledger-derived balance, target progress percentage, and linked split rule.",
    response_description="Wallet details",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Wallet not found"},
    },
)
def get_wallet(
    wallet_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> WalletResponse:
    return wallet_service.get_wallet(db, user=current_user, wallet_id=wallet_id)


@router.patch(
    "/{wallet_id}",
    response_model=WalletResponse,
    summary="Update wallet",
    description="Partially updates a wallet's name, category, description, or informational savings target.",
    response_description="Wallet updated",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Wallet not found"},
        409: {"description": "A wallet with this name already exists"},
    },
)
def update_wallet(
    wallet_id: UUID,
    payload: WalletUpdate,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> WalletResponse:
    return wallet_service.update_wallet(
        db,
        user=current_user,
        wallet_id=wallet_id,
        payload=payload,
        ip_address=get_client_ip(request),
    )


@router.delete(
    "/{wallet_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Soft-delete wallet",
    description="Soft-deletes a wallet only if its ledger balance is `0` and no non-deleted split rule points to it.",
    response_description="Wallet deleted",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Wallet not found"},
        409: {"description": "Wallet has a non-zero balance or a linked split rule"},
    },
)
def delete_wallet(
    wallet_id: UUID,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> Response:
    wallet_service.delete_wallet(
        db,
        user=current_user,
        wallet_id=wallet_id,
        ip_address=get_client_ip(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
