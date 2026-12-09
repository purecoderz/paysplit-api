from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status

from app.api.deps import DbSession, KycApprovedUser, VerifiedEmailUser
from app.schemas.split_rule import SplitRuleCreate, SplitRuleResponse, SplitRuleUpdate
from app.services import split_rule as split_rule_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/split-rules", tags=["Split Rules"])


@router.post(
    "",
    response_model=SplitRuleResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_split_rule(
    payload: SplitRuleCreate,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.create_split_rule(
        db,
        user=current_user,
        payload=payload,
        ip_address=get_client_ip(request),
    )


@router.get("", response_model=list[SplitRuleResponse])
def list_split_rules(
    current_user: VerifiedEmailUser,
    db: DbSession,
    rule_status: Literal["all", "draft", "active", "paused"] = Query(
        default="all", alias="status"
    ),
) -> list[SplitRuleResponse]:
    return split_rule_service.list_split_rules(
        db, user=current_user, status_filter=rule_status
    )


@router.get("/{rule_id}", response_model=SplitRuleResponse)
def get_split_rule(
    rule_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.get_split_rule(
        db, user=current_user, rule_id=rule_id
    )


@router.patch("/{rule_id}", response_model=SplitRuleResponse)
def update_split_rule(
    rule_id: UUID,
    payload: SplitRuleUpdate,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.update_split_rule(
        db,
        user=current_user,
        rule_id=rule_id,
        payload=payload,
        ip_address=get_client_ip(request),
    )


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_split_rule(
    rule_id: UUID,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> Response:
    split_rule_service.delete_split_rule(
        db,
        user=current_user,
        rule_id=rule_id,
        ip_address=get_client_ip(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{rule_id}/activate", response_model=SplitRuleResponse)
def activate_split_rule(
    rule_id: UUID,
    request: Request,
    current_user: KycApprovedUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.activate_split_rule(
        db,
        user=current_user,
        rule_id=rule_id,
        ip_address=get_client_ip(request),
    )


@router.post("/{rule_id}/pause", response_model=SplitRuleResponse)
def pause_split_rule(
    rule_id: UUID,
    request: Request,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.pause_split_rule(
        db,
        user=current_user,
        rule_id=rule_id,
        ip_address=get_client_ip(request),
    )


@router.post("/{rule_id}/resume", response_model=SplitRuleResponse)
def resume_split_rule(
    rule_id: UUID,
    request: Request,
    current_user: KycApprovedUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.resume_split_rule(
        db,
        user=current_user,
        rule_id=rule_id,
        ip_address=get_client_ip(request),
    )
