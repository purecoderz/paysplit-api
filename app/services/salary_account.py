import logging

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.audit_log import AuditActorType
from app.models.ledger import LedgerAccount, LedgerAccountType
from app.models.salary_account import SalaryAccount, SalaryAccountStatus
from app.models.user import User
from app.ports.payments import PaymentProvider, PaymentProviderError
from app.schemas.salary_account import (
    BankResponse,
    ResolveAccountRequest,
    ResolveAccountResponse,
    SalaryAccountResponse,
)
from app.services.audit import log_audit
from app.services.ledger import (
    get_account_balance,
    get_or_create_user_singleton_account,
)

logger = logging.getLogger(__name__)


def _derive_salary_balances(
    db: Session, *, account: SalaryAccount
) -> tuple[int, int]:
    available_balance = get_account_balance(db, account.ledger_account_id)
    transit_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.user_id == account.user_id,
            LedgerAccount.account_type == LedgerAccountType.TRANSFER_IN_TRANSIT.value,
            LedgerAccount.currency == account.currency,
        )
    )
    pending_reserved = (
        get_account_balance(db, transit_account.id)
        if transit_account is not None
        else 0
    )
    return available_balance, pending_reserved


def _to_salary_account_response(
    db: Session, *, account: SalaryAccount
) -> SalaryAccountResponse:
    available_balance, pending_reserved = _derive_salary_balances(db, account=account)
    return SalaryAccountResponse(
        id=account.id,
        provider=account.provider,
        account_number=account.account_number,
        account_name=account.account_name,
        bank_name=account.bank_name,
        bank_code=account.bank_code,
        currency=account.currency,
        status=account.status,
        available_balance_minor=available_balance,
        pending_reserved_minor=pending_reserved,
        created_at=account.created_at,
        updated_at=account.updated_at,
    )


def provision_salary_account(
    db: Session,
    *,
    user: User,
    payment_provider: PaymentProvider,
    ip_address: str | None = None,
) -> SalaryAccountResponse:
    existing = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    if existing is not None and existing.status == SalaryAccountStatus.ACTIVE.value:
        return _to_salary_account_response(db, account=existing)

    try:
        result = payment_provider.create_virtual_account(
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            phone_number=user.phone_number,
        )
    except PaymentProviderError as exc:
        logger.warning(
            "Salary account provisioning failed: status_code=%s provider_code=%s message=%s",
            exc.status_code,
            exc.provider_code,
            str(exc),
        )
        http_status = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if exc.retryable
            else status.HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(
            status_code=http_status,
            detail="Unable to provision dedicated salary account right now. Please try again.",
        ) from exc

    ledger_account = get_or_create_user_singleton_account(
        db,
        user_id=user.id,
        account_type=LedgerAccountType.USER_SALARY,
        currency=result.currency,
        name=f"Salary Account ({result.currency})",
    )

    if existing is not None:
        existing.provider = result.provider
        existing.provider_customer_id = result.provider_customer_id
        existing.provider_account_id = result.provider_account_id
        existing.account_number = result.account_number
        existing.account_name = result.account_name
        existing.bank_name = result.bank_name
        existing.bank_code = result.bank_code
        existing.currency = result.currency
        existing.status = SalaryAccountStatus(result.status).value
        existing.ledger_account_id = ledger_account.id
        account = existing
    else:
        account = SalaryAccount(
            user_id=user.id,
            provider=result.provider,
            provider_customer_id=result.provider_customer_id,
            provider_account_id=result.provider_account_id,
            account_number=result.account_number,
            account_name=result.account_name,
            bank_name=result.bank_name,
            bank_code=result.bank_code,
            currency=result.currency,
            status=SalaryAccountStatus(result.status).value,
            ledger_account_id=ledger_account.id,
        )
        try:
            with db.begin_nested():
                db.add(account)
                db.flush()
        except IntegrityError:
            raced = db.scalar(
                select(SalaryAccount).where(SalaryAccount.user_id == user.id)
            )
            if raced is not None:
                return _to_salary_account_response(db, account=raced)
            raise

    log_audit(
        db,
        actor_type=AuditActorType.CUSTOMER,
        actor_id=user.id,
        action="salary_account.provisioned",
        entity_type="salary_account",
        entity_id=account.id,
        ip_address=ip_address,
        details={
            "provider": account.provider,
            "bank_name": account.bank_name,
            "bank_code": account.bank_code,
            "currency": account.currency,
            "status": account.status,
        },
    )
    db.commit()
    db.refresh(account)
    return _to_salary_account_response(db, account=account)


def get_salary_account(db: Session, *, user: User) -> SalaryAccountResponse:
    account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dedicated salary account has not been provisioned yet.",
        )
    return _to_salary_account_response(db, account=account)


def list_banks(
    *, payment_provider: PaymentProvider, country: str = "nigeria"
) -> list[BankResponse]:
    try:
        banks = payment_provider.list_banks(country=country)
    except PaymentProviderError as exc:
        logger.warning(
            "Bank list fetch failed: status_code=%s provider_code=%s message=%s",
            exc.status_code,
            exc.provider_code,
            str(exc),
        )
        http_status = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if exc.retryable
            else status.HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(
            status_code=http_status,
            detail="Unable to fetch supported banks right now.",
        ) from exc

    return [
        BankResponse(
            name=b.name, code=b.code, country=b.country, currency=b.currency
        )
        for b in banks
    ]


def resolve_bank_account(
    *, payment_provider: PaymentProvider, payload: ResolveAccountRequest
) -> ResolveAccountResponse:
    try:
        resolved = payment_provider.resolve_bank_account(
            bank_code=payload.bank_code,
            account_number=payload.account_number,
        )
    except PaymentProviderError as exc:
        if exc.status_code in (400, 404, 422):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        http_status = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if exc.retryable
            else status.HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(
            status_code=http_status,
            detail="Unable to resolve bank account right now.",
        ) from exc

    return ResolveAccountResponse(
        bank_code=resolved.bank_code,
        account_number=resolved.account_number,
        account_name=resolved.account_name,
    )
