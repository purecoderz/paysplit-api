from datetime import UTC, datetime
import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.security import hash_password, verify_password
from app.models.admin_payin_run import AdminPayInRun, AdminPayInRunStatus
from app.models.audit_log import AuditActorType
from app.models.auth_token import TokenType
from app.models.beneficiary import Beneficiary
from app.models.outbound_transfer import OutboundTransfer, OutboundTransferStatus
from app.models.salary_account import SalaryAccount, SalaryAccountStatus
from app.models.salary_inflow import SalaryInflow, SalaryInflowStatus
from app.models.split_execution import SplitExecution, SplitTriggerType
from app.models.split_rule import SplitRule, SplitRuleStatus
from app.models.user import KycStatus, User, UserRole
from app.models.wallet import Wallet
from app.ports.payments import PaymentProvider, PaymentProviderError
from app.schemas.admin import (
    AdminBeneficiarySummary,
    AdminChangePasswordRequest,
    AdminOverviewResponse,
    AdminPayInCreateRequest,
    AdminPayInPreviewResponse,
    AdminPayInRunListResponse,
    AdminPayInRunResponse,
    AdminProfileUpdateRequest,
    AdminReconciliationResponse,
    AdminReconciliationRunResponse,
    AdminReconciliationTransferItem,
    AdminSalaryAccountSummary,
    AdminSalaryTransactionItem,
    AdminSalaryTransactionListResponse,
    AdminSplitExecutionSummary,
    AdminSplitRuleSummary,
    AdminUserDetailResponse,
    AdminUserListResponse,
    AdminUserSummary,
    AdminWalletSummary,
)
from app.schemas.auth import LoginRequest, TokenResponse
from app.services.audit import log_audit, log_security_event
from app.services.auth import (
    _invalid_credentials,
    _issue_token_pair,
    _revoke_unused_tokens,
)
from app.services.ledger import get_balances_for_accounts
from app.services.reconciliation import reconcile_pending_transfers
from app.services.webhook import process_payment_webhook


def _mask_email(email: str) -> str:
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    if len(local) <= 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}*"
    else:
        masked_local = f"{local[0]}***{local[-1]}"
    return f"{masked_local}@{domain}"


def _mask_account_number(account_number: str) -> str:
    cleaned = account_number.strip()
    if len(cleaned) <= 4:
        return "*" * len(cleaned)
    return ("*" * (len(cleaned) - 4)) + cleaned[-4:]


def _payin_eligibility(
    user: User, salary_account: SalaryAccount | None
) -> tuple[bool, str | None]:
    if not user.is_active:
        return False, "User account is inactive."
    if not user.is_email_verified:
        return False, "User email is not verified."
    if not user.is_kyc_verified:
        return False, f"User KYC is not approved (status={user.kyc_status})."
    if salary_account is None:
        return False, "User has not provisioned a salary account."
    if salary_account.status != SalaryAccountStatus.ACTIVE.value:
        return False, f"Salary account is not active (status={salary_account.status})."
    return True, None


def _to_user_summary(
    user: User, salary_account: SalaryAccount | None
) -> AdminUserSummary:
    eligible, reason = _payin_eligibility(user, salary_account)
    return AdminUserSummary(
        id=user.id,
        email_masked=_mask_email(user.email),
        first_name=user.first_name,
        last_name=user.last_name,
        country=user.country,
        kyc_status=user.kyc_status,
        kyc_tier=user.kyc_tier,
        is_email_verified=user.is_email_verified,
        is_active=user.is_active,
        has_active_salary_account=(
            salary_account is not None
            and salary_account.status == SalaryAccountStatus.ACTIVE.value
        ),
        payin_eligible=eligible,
        payin_ineligibility_reason=reason,
        created_at=user.created_at,
    )


def _to_salary_account_summary(
    salary_account: SalaryAccount, balance_minor: int
) -> AdminSalaryAccountSummary:
    return AdminSalaryAccountSummary(
        id=salary_account.id,
        provider=salary_account.provider,
        account_number_masked=_mask_account_number(salary_account.account_number),
        account_name=salary_account.account_name,
        bank_name=salary_account.bank_name,
        bank_code=salary_account.bank_code,
        currency=salary_account.currency,
        status=salary_account.status,
        balance_minor=balance_minor,
        created_at=salary_account.created_at,
    )


def _to_split_rule_summary(rule: SplitRule) -> AdminSplitRuleSummary:
    dest_type = "wallet" if rule.wallet_id is not None else "beneficiary"
    return AdminSplitRuleSummary(
        id=rule.id,
        name=rule.name,
        destination_type=dest_type,
        wallet_id=rule.wallet_id,
        beneficiary_id=rule.beneficiary_id,
        method=rule.method,
        fixed_amount_minor=rule.fixed_amount_minor,
        percentage_bps=rule.percentage_bps,
        priority=rule.priority,
        status=rule.status,
    )


def _to_split_execution_summary(
    execution: SplitExecution,
) -> AdminSplitExecutionSummary:
    return AdminSplitExecutionSummary(
        id=execution.id,
        reference=execution.reference,
        salary_inflow_id=execution.salary_inflow_id,
        pay_cycle=execution.pay_cycle,
        trigger_type=execution.trigger_type,
        source_amount_minor=execution.source_amount_minor,
        total_wallet_allocated_minor=execution.total_wallet_allocated_minor,
        total_beneficiary_allocated_minor=execution.total_beneficiary_allocated_minor,
        remaining_amount_minor=execution.remaining_amount_minor,
        status=execution.status,
        started_at=execution.started_at,
        completed_at=execution.completed_at,
    )


def login_admin(
    db: Session,
    *,
    payload: LoginRequest,
    ip_address: str | None = None,
) -> TokenResponse:
    email = payload.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(payload.password, user.hashed_password):
        log_security_event(
            actor_type=AuditActorType.ADMIN,
            actor_id=user.id if user else None,
            action="admin.login_failed",
            ip_address=ip_address,
            details={"reason": "invalid_credentials"},
        )
        raise _invalid_credentials()

    if not user.is_active:
        log_security_event(
            actor_type=AuditActorType.ADMIN,
            actor_id=user.id,
            action="admin.login_failed",
            ip_address=ip_address,
            details={"reason": "inactive_user"},
        )
        raise _invalid_credentials()

    if not user.is_admin:
        log_security_event(
            actor_type=user.role,
            actor_id=user.id,
            action="admin.login_denied_non_admin",
            ip_address=ip_address,
            details={"role": user.role},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )

    now = datetime.now(UTC)
    tokens = _issue_token_pair(db, user, now)
    log_audit(
        db,
        actor_type=AuditActorType.ADMIN,
        actor_id=user.id,
        action="admin.login",
        entity_type="user",
        entity_id=str(user.id),
        ip_address=ip_address,
    )
    db.commit()
    return tokens


def update_admin_profile(
    db: Session,
    *,
    admin: User,
    payload: AdminProfileUpdateRequest,
    ip_address: str | None = None,
) -> User:
    changed: list[str] = []
    if payload.first_name is not None and payload.first_name != admin.first_name:
        admin.first_name = payload.first_name
        changed.append("first_name")
    if payload.last_name is not None and payload.last_name != admin.last_name:
        admin.last_name = payload.last_name
        changed.append("last_name")
    if payload.phone_number is not None and payload.phone_number != admin.phone_number:
        admin.phone_number = payload.phone_number
        changed.append("phone_number")

    log_audit(
        db,
        actor_type=AuditActorType.ADMIN,
        actor_id=admin.id,
        action="admin.profile_updated",
        entity_type="user",
        entity_id=str(admin.id),
        ip_address=ip_address,
        details={"changed_fields": changed},
    )
    db.commit()
    db.refresh(admin)
    return admin


def change_admin_password(
    db: Session,
    *,
    admin: User,
    payload: AdminChangePasswordRequest,
    ip_address: str | None = None,
) -> None:
    if not verify_password(payload.current_password, admin.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect.",
        )
    now = datetime.now(UTC)
    admin.hashed_password = hash_password(payload.new_password)
    _revoke_unused_tokens(db, user_id=admin.id, token_type=TokenType.REFRESH, now=now)
    log_audit(
        db,
        actor_type=AuditActorType.ADMIN,
        actor_id=admin.id,
        action="admin.password_changed",
        entity_type="user",
        entity_id=str(admin.id),
        ip_address=ip_address,
    )
    db.commit()


def get_admin_overview(db: Session) -> AdminOverviewResponse:
    total_users = (
        db.scalar(
            select(func.count(User.id)).where(User.role == UserRole.CUSTOMER.value)
        )
        or 0
    )
    verified_users = (
        db.scalar(
            select(func.count(User.id)).where(
                User.role == UserRole.CUSTOMER.value,
                User.kyc_status == KycStatus.APPROVED.value,
            )
        )
        or 0
    )
    unverified_users = total_users - verified_users
    total_confirmed_salary_minor = (
        db.scalar(
            select(func.coalesce(func.sum(SalaryInflow.amount_minor), 0)).where(
                SalaryInflow.status == SalaryInflowStatus.CONFIRMED.value
            )
        )
        or 0
    )
    return AdminOverviewResponse(
        total_users=int(total_users),
        verified_users=int(verified_users),
        unverified_users=int(unverified_users),
        total_confirmed_salary_minor=int(total_confirmed_salary_minor),
        currency="NGN",
    )


def list_admin_users(
    db: Session,
    *,
    q: str | None = None,
    kyc_status: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> AdminUserListResponse:
    stmt = select(User).where(User.role == UserRole.CUSTOMER.value)
    count_stmt = select(func.count(User.id)).where(User.role == UserRole.CUSTOMER.value)

    if q and q.strip():
        pattern = f"%{q.strip().lower()}%"
        search_filter = or_(
            func.lower(User.email).like(pattern),
            func.lower(User.first_name).like(pattern),
            func.lower(User.last_name).like(pattern),
        )
        stmt = stmt.where(search_filter)
        count_stmt = count_stmt.where(search_filter)

    if kyc_status and kyc_status.strip():
        normalized_status = kyc_status.strip().lower()
        stmt = stmt.where(User.kyc_status == normalized_status)
        count_stmt = count_stmt.where(User.kyc_status == normalized_status)

    total = int(db.scalar(count_stmt) or 0)
    users = list(
        db.scalars(
            stmt.order_by(User.created_at.desc()).limit(limit).offset(offset)
        ).all()
    )

    user_ids = [u.id for u in users]
    salary_accounts_by_user: dict[uuid.UUID, SalaryAccount] = {}
    if user_ids:
        accounts = db.scalars(
            select(SalaryAccount).where(SalaryAccount.user_id.in_(user_ids))
        ).all()
        for acc in accounts:
            salary_accounts_by_user[acc.user_id] = acc

    items = [
        _to_user_summary(u, salary_accounts_by_user.get(u.id)) for u in users
    ]
    return AdminUserListResponse(
        items=items, total=total, limit=limit, offset=offset
    )


def get_admin_user_detail(
    db: Session, *, user_id: uuid.UUID
) -> AdminUserDetailResponse:
    user = db.get(User, user_id)
    if user is None or user.role != UserRole.CUSTOMER.value:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    wallets = list(
        db.scalars(
            select(Wallet)
            .where(Wallet.user_id == user.id, Wallet.deleted_at.is_(None))
            .order_by(Wallet.created_at.asc())
        ).all()
    )
    beneficiaries = list(
        db.scalars(
            select(Beneficiary)
            .where(Beneficiary.user_id == user.id, Beneficiary.deleted_at.is_(None))
            .order_by(Beneficiary.created_at.asc())
        ).all()
    )
    rules = list(
        db.scalars(
            select(SplitRule)
            .where(SplitRule.user_id == user.id, SplitRule.deleted_at.is_(None))
            .order_by(SplitRule.priority.asc(), SplitRule.created_at.asc())
        ).all()
    )
    recent_splits = list(
        db.scalars(
            select(SplitExecution)
            .where(SplitExecution.user_id == user.id)
            .order_by(SplitExecution.started_at.desc())
            .limit(20)
        ).all()
    )

    ledger_ids = [w.ledger_account_id for w in wallets]
    if salary_account is not None:
        ledger_ids.append(salary_account.ledger_account_id)
    balances = get_balances_for_accounts(db, ledger_ids) if ledger_ids else {}

    salary_account_summary = (
        _to_salary_account_summary(
            salary_account, balances.get(salary_account.ledger_account_id, 0)
        )
        if salary_account is not None
        else None
    )

    return AdminUserDetailResponse(
        user=_to_user_summary(user, salary_account),
        salary_account=salary_account_summary,
        wallets=[
            AdminWalletSummary(
                id=w.id,
                name=w.name,
                category=w.category,
                target_minor=w.target_minor,
                currency=w.currency,
                balance_minor=balances.get(w.ledger_account_id, 0),
            )
            for w in wallets
        ],
        beneficiaries=[
            AdminBeneficiarySummary(
                id=b.id,
                name=b.name,
                category=b.category,
                bank_name=b.bank_name,
                bank_code=b.bank_code,
                account_number_masked=b.account_number_masked,
                account_name=b.account_name,
                currency=b.currency,
            )
            for b in beneficiaries
        ],
        split_rules=[_to_split_rule_summary(r) for r in rules],
        recent_splits=[_to_split_execution_summary(s) for s in recent_splits],
    )


def list_admin_salary_transactions(
    db: Session,
    *,
    user_id: uuid.UUID | None = None,
    status_filter: str | None = None,
    is_admin_test: bool | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = 20,
    offset: int = 0,
) -> AdminSalaryTransactionListResponse:
    stmt = select(SalaryInflow)
    count_stmt = select(func.count(SalaryInflow.id))

    if user_id is not None:
        stmt = stmt.where(SalaryInflow.user_id == user_id)
        count_stmt = count_stmt.where(SalaryInflow.user_id == user_id)
    if status_filter and status_filter.strip():
        normalized = status_filter.strip().lower()
        stmt = stmt.where(SalaryInflow.status == normalized)
        count_stmt = count_stmt.where(SalaryInflow.status == normalized)
    if is_admin_test is not None:
        stmt = stmt.where(SalaryInflow.is_admin_test == is_admin_test)
        count_stmt = count_stmt.where(SalaryInflow.is_admin_test == is_admin_test)
    if from_date is not None:
        stmt = stmt.where(SalaryInflow.confirmed_at >= from_date)
        count_stmt = count_stmt.where(SalaryInflow.confirmed_at >= from_date)
    if to_date is not None:
        stmt = stmt.where(SalaryInflow.confirmed_at <= to_date)
        count_stmt = count_stmt.where(SalaryInflow.confirmed_at <= to_date)

    total = int(db.scalar(count_stmt) or 0)
    rows = list(
        db.scalars(
            stmt.order_by(SalaryInflow.confirmed_at.desc()).limit(limit).offset(offset)
        ).all()
    )
    return AdminSalaryTransactionListResponse(
        items=[
            AdminSalaryTransactionItem(
                id=r.id,
                user_id=r.user_id,
                salary_account_id=r.salary_account_id,
                provider=r.provider,
                provider_reference=r.provider_reference,
                amount_minor=r.amount_minor,
                allocated_amount_minor=r.allocated_amount_minor,
                fee_minor=r.fee_minor,
                currency=r.currency,
                pay_cycle=r.pay_cycle,
                status=r.status,
                is_admin_test=r.is_admin_test,
                confirmed_at=r.confirmed_at,
                created_at=r.created_at,
            )
            for r in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_admin_payin_preview(
    db: Session, *, user_id: uuid.UUID
) -> AdminPayInPreviewResponse:
    user = db.get(User, user_id)
    if user is None or user.role != UserRole.CUSTOMER.value:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == user.id)
    )
    eligible, reason = _payin_eligibility(user, salary_account)

    salary_account_summary = None
    if salary_account is not None:
        balances = get_balances_for_accounts(db, [salary_account.ledger_account_id])
        salary_account_summary = _to_salary_account_summary(
            salary_account, balances.get(salary_account.ledger_account_id, 0)
        )

    active_rules = list(
        db.scalars(
            select(SplitRule)
            .where(
                SplitRule.user_id == user.id,
                SplitRule.status == SplitRuleStatus.ACTIVE.value,
                SplitRule.deleted_at.is_(None),
            )
            .order_by(SplitRule.priority.asc(), SplitRule.created_at.asc())
        ).all()
    )

    return AdminPayInPreviewResponse(
        user_id=user.id,
        payin_eligible=eligible,
        payin_ineligibility_reason=reason,
        salary_account=salary_account_summary,
        active_rules=[_to_split_rule_summary(r) for r in active_rules],
    )


def _to_payin_run_response(
    db: Session, run: AdminPayInRun
) -> AdminPayInRunResponse:
    split_summary = None
    if run.split_execution_id is not None:
        execution = db.get(SplitExecution, run.split_execution_id)
        if execution is not None:
            split_summary = _to_split_execution_summary(execution)
    return AdminPayInRunResponse(
        id=run.id,
        admin_user_id=run.admin_user_id,
        target_user_id=run.target_user_id,
        salary_account_id=run.salary_account_id,
        amount_minor=run.amount_minor,
        currency=run.currency,
        provider=run.provider,
        provider_reference=run.provider_reference,
        idempotency_key=run.idempotency_key,
        salary_inflow_id=run.salary_inflow_id,
        split_execution_id=run.split_execution_id,
        status=run.status,
        failure_reason=run.failure_reason,
        created_at=run.created_at,
        split_execution=split_summary,
    )


def create_admin_test_payin(
    db: Session,
    *,
    admin: User,
    payload: AdminPayInCreateRequest,
    payment_provider: PaymentProvider,
    idempotency_key: str | None = None,
    ip_address: str | None = None,
) -> AdminPayInRunResponse:
    cleaned_idem_key = idempotency_key.strip() if idempotency_key else None
    if cleaned_idem_key:
        existing_run = db.scalar(
            select(AdminPayInRun).where(
                AdminPayInRun.idempotency_key == cleaned_idem_key
            )
        )
        if existing_run is not None:
            return _to_payin_run_response(db, existing_run)

    target_user = db.get(User, payload.user_id)
    if target_user is None or target_user.role != UserRole.CUSTOMER.value:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target user not found.",
        )

    salary_account = db.scalar(
        select(SalaryAccount).where(SalaryAccount.user_id == target_user.id)
    )
    eligible, reason = _payin_eligibility(target_user, salary_account)
    if not eligible or salary_account is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=reason or "Target user is not eligible for test pay-in.",
        )

    if salary_account.currency != payload.currency:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Currency mismatch: salary account uses {salary_account.currency}, "
                f"got {payload.currency}."
            ),
        )

    run_id = uuid.uuid4()
    provider_reference = f"adm-payin-{run_id.hex}"

    try:
        signed_webhook = payment_provider.build_test_payin_webhook(
            account_number=salary_account.account_number,
            amount_minor=payload.amount_minor,
            currency=payload.currency,
            reference=provider_reference,
            customer_email=target_user.email,
        )
    except PaymentProviderError as exc:
        raise HTTPException(
            status_code=exc.status_code or status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    run = AdminPayInRun(
        id=run_id,
        admin_user_id=admin.id,
        target_user_id=target_user.id,
        salary_account_id=salary_account.id,
        amount_minor=payload.amount_minor,
        currency=payload.currency,
        provider=payment_provider.provider_name,
        provider_reference=provider_reference,
        idempotency_key=cleaned_idem_key,
        status=AdminPayInRunStatus.PENDING.value,
    )
    db.add(run)
    db.commit()

    try:
        ack = process_payment_webhook(
            db,
            provider_name=payment_provider.provider_name,
            headers=signed_webhook.headers,
            raw_body=signed_webhook.raw_body,
            payment_provider=payment_provider,
            ip_address=ip_address,
            is_admin_test=True,
        )
    except Exception as exc:
        db.rollback()
        run_refreshed = db.get(AdminPayInRun, run_id)
        if run_refreshed is not None:
            run_refreshed.status = AdminPayInRunStatus.FAILED.value
            run_refreshed.failure_reason = str(exc)[:500]
            log_audit(
                db,
                actor_type=AuditActorType.ADMIN,
                actor_id=admin.id,
                action="admin.test_payin_failed",
                entity_type="admin_payin_run",
                entity_id=str(run_id),
                ip_address=ip_address,
                details={
                    "target_user_id": str(target_user.id),
                    "amount_minor": payload.amount_minor,
                    "currency": payload.currency,
                    "error": str(exc)[:200],
                },
            )
            db.commit()
        raise

    run_refreshed = db.get(AdminPayInRun, run_id)
    assert run_refreshed is not None
    run_refreshed.salary_inflow_id = ack.inflow_id
    if ack.inflow_id is not None:
        auto_split = db.scalar(
            select(SplitExecution).where(
                SplitExecution.salary_inflow_id == ack.inflow_id,
                SplitExecution.trigger_type == SplitTriggerType.AUTOMATIC.value,
            )
        )
        if auto_split is not None:
            run_refreshed.split_execution_id = auto_split.id
        run_refreshed.status = AdminPayInRunStatus.COMPLETED.value
    else:
        run_refreshed.status = AdminPayInRunStatus.FAILED.value
        run_refreshed.failure_reason = f"Webhook returned status={ack.status}."

    log_audit(
        db,
        actor_type=AuditActorType.ADMIN,
        actor_id=admin.id,
        action="admin.test_payin_triggered",
        entity_type="admin_payin_run",
        entity_id=str(run_refreshed.id),
        ip_address=ip_address,
        details={
            "target_user_id": str(target_user.id),
            "salary_account_id": str(salary_account.id),
            "amount_minor": payload.amount_minor,
            "currency": payload.currency,
            "provider_reference": provider_reference,
            "salary_inflow_id": (
                str(run_refreshed.salary_inflow_id)
                if run_refreshed.salary_inflow_id
                else None
            ),
            "split_execution_id": (
                str(run_refreshed.split_execution_id)
                if run_refreshed.split_execution_id
                else None
            ),
            "status": run_refreshed.status,
        },
    )
    db.commit()
    db.refresh(run_refreshed)
    return _to_payin_run_response(db, run_refreshed)


def list_admin_payin_runs(
    db: Session,
    *,
    user_id: uuid.UUID | None = None,
    limit: int = 20,
    offset: int = 0,
) -> AdminPayInRunListResponse:
    stmt = select(AdminPayInRun)
    count_stmt = select(func.count(AdminPayInRun.id))
    if user_id is not None:
        stmt = stmt.where(AdminPayInRun.target_user_id == user_id)
        count_stmt = count_stmt.where(AdminPayInRun.target_user_id == user_id)

    total = int(db.scalar(count_stmt) or 0)
    runs = list(
        db.scalars(
            stmt.order_by(AdminPayInRun.created_at.desc()).limit(limit).offset(offset)
        ).all()
    )
    return AdminPayInRunListResponse(
        items=[_to_payin_run_response(db, r) for r in runs],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_admin_payin_run(
    db: Session, *, run_id: uuid.UUID
) -> AdminPayInRunResponse:
    run = db.get(AdminPayInRun, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Admin pay-in run not found.",
        )
    return _to_payin_run_response(db, run)


def get_admin_reconciliation(
    db: Session, *, limit: int = 50
) -> AdminReconciliationResponse:
    pending_count = int(
        db.scalar(
            select(func.count(OutboundTransfer.id)).where(
                OutboundTransfer.status == OutboundTransferStatus.PENDING.value
            )
        )
        or 0
    )
    retrying_count = int(
        db.scalar(
            select(func.count(OutboundTransfer.id)).where(
                OutboundTransfer.status == OutboundTransferStatus.RETRYING.value
            )
        )
        or 0
    )
    failed_count = int(
        db.scalar(
            select(func.count(OutboundTransfer.id)).where(
                OutboundTransfer.status == OutboundTransferStatus.FAILED.value
            )
        )
        or 0
    )
    reversed_count = int(
        db.scalar(
            select(func.count(OutboundTransfer.id)).where(
                OutboundTransfer.status == OutboundTransferStatus.REVERSED.value
            )
        )
        or 0
    )

    rows = db.execute(
        select(OutboundTransfer, Beneficiary)
        .join(Beneficiary, OutboundTransfer.beneficiary_id == Beneficiary.id)
        .where(
            OutboundTransfer.status.in_(
                [
                    OutboundTransferStatus.PENDING.value,
                    OutboundTransferStatus.RETRYING.value,
                    OutboundTransferStatus.FAILED.value,
                    OutboundTransferStatus.REVERSED.value,
                ]
            )
        )
        .order_by(OutboundTransfer.updated_at.desc())
        .limit(limit)
    ).all()

    items = [
        AdminReconciliationTransferItem(
            id=transfer.id,
            user_id=transfer.user_id,
            split_execution_id=transfer.split_execution_id,
            split_allocation_id=transfer.split_allocation_id,
            beneficiary_id=transfer.beneficiary_id,
            beneficiary_name=beneficiary.name,
            beneficiary_account_masked=beneficiary.account_number_masked,
            bank_code=beneficiary.bank_code,
            amount_minor=transfer.amount_minor,
            currency=transfer.currency,
            provider=transfer.provider,
            idempotency_key=transfer.idempotency_key,
            provider_transfer_code=transfer.provider_transfer_code,
            provider_reference=transfer.provider_reference,
            status=transfer.status,
            retry_count=transfer.retry_count,
            next_retry_at=transfer.next_retry_at,
            failure_reason=transfer.failure_reason,
            created_at=transfer.created_at,
            updated_at=transfer.updated_at,
        )
        for transfer, beneficiary in rows
    ]

    return AdminReconciliationResponse(
        pending_count=pending_count,
        retrying_count=retrying_count,
        failed_count=failed_count,
        reversed_count=reversed_count,
        items=items,
    )


def run_admin_reconciliation(
    db: Session,
    *,
    admin: User,
    payment_provider: PaymentProvider,
    ip_address: str | None = None,
) -> AdminReconciliationRunResponse:
    summary = reconcile_pending_transfers(
        db,
        payment_provider=payment_provider,
    )
    log_audit(
        db,
        actor_type=AuditActorType.ADMIN,
        actor_id=admin.id,
        action="admin.reconciliation_run",
        entity_type="reconciliation",
        entity_id="outbound_transfers",
        ip_address=ip_address,
        details={
            "checked": summary.checked,
            "settled": summary.settled,
            "retried": summary.retried,
            "reversed": summary.reversed,
            "still_pending": summary.still_pending,
            "errors": summary.errors,
        },
    )
    db.commit()
    return AdminReconciliationRunResponse(
        checked=summary.checked,
        settled=summary.settled,
        retried=summary.retried,
        reversed=summary.reversed,
        still_pending=summary.still_pending,
        errors=summary.errors,
    )
