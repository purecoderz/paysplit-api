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


@router.get("", response_model=list[WalletResponse])
def list_wallets(
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> list[WalletResponse]:
    return wallet_service.list_wallets(db, user=current_user)


@router.get("/{wallet_id}", response_model=WalletResponse)
def get_wallet(
    wallet_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> WalletResponse:
    return wallet_service.get_wallet(db, user=current_user, wallet_id=wallet_id)


@router.patch("/{wallet_id}", response_model=WalletResponse)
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


@router.delete("/{wallet_id}", status_code=status.HTTP_204_NO_CONTENT)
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
