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
    summary="Create a draft salary split rule",
    description="Creates a `draft` split rule targeting either a wallet or a beneficiary (`fixed` kobo amount or `percentage` in basis points `1..10000`, priority `1..10`). Maximum one non-deleted rule per destination.",
    response_description="Draft split rule created",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Target wallet or beneficiary not found"},
        409: {"description": "A split rule already exists for this destination"},
    },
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


@router.get(
    "",
    response_model=list[SplitRuleResponse],
    summary="List split rules",
    description="Lists the customer's split rules ordered by priority, optionally filtered by status (`all`, `draft`, `active`, `paused`).",
    response_description="List of split rules",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
    },
)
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


@router.get(
    "/{rule_id}",
    response_model=SplitRuleResponse,
    summary="Get split rule details",
    description="Returns a single split rule owned by the customer.",
    response_description="Split rule details",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Split rule not found"},
    },
)
def get_split_rule(
    rule_id: UUID,
    current_user: VerifiedEmailUser,
    db: DbSession,
) -> SplitRuleResponse:
    return split_rule_service.get_split_rule(
        db, user=current_user, rule_id=rule_id
    )


@router.patch(
    "/{rule_id}",
    response_model=SplitRuleResponse,
    summary="Update split rule",
    description="Updates rule name, destination, method, value, or priority. If the rule is active, ensures total active percentage rules remain `<= 10000` bps (100%).",
    response_description="Split rule updated",
    responses={
        400: {"description": "Total active percentage rules would exceed 100% (10000 bps)"},
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Split rule or target destination not found"},
        409: {"description": "A split rule already exists for the target destination"},
    },
)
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


@router.delete(
    "/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Soft-delete split rule",
    description="Soft-deletes a split rule without altering historical split execution snapshots.",
    response_description="Split rule deleted",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Split rule not found"},
    },
)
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


@router.post(
    "/{rule_id}/activate",
    response_model=SplitRuleResponse,
    summary="Activate a draft split rule",
    description="Transitions a `draft` rule to `active` so it runs on confirmed salary inflows. Requires approved KYC and active percentage total `<= 10000` bps.",
    response_description="Split rule activated",
    responses={
        400: {"description": "Total active percentage rules would exceed 100% (10000 bps)"},
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification and KYC approval required"},
        404: {"description": "Split rule or target destination not found"},
        409: {"description": "Rule is paused; use /resume instead"},
    },
)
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


@router.post(
    "/{rule_id}/pause",
    response_model=SplitRuleResponse,
    summary="Pause an active split rule",
    description="Transitions an `active` rule to `paused` so it is skipped during automatic and manual splits.",
    response_description="Split rule paused",
    responses={
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification required"},
        404: {"description": "Split rule not found"},
        409: {"description": "Draft rules cannot be paused; activate the rule first"},
    },
)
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


@router.post(
    "/{rule_id}/resume",
    response_model=SplitRuleResponse,
    summary="Resume a paused split rule",
    description="Transitions a `paused` rule back to `active`. Requires approved KYC and active percentage total `<= 10000` bps.",
    response_description="Split rule resumed",
    responses={
        400: {"description": "Total active percentage rules would exceed 100% (10000 bps)"},
        401: {"description": "Missing, invalid, or expired bearer token"},
        403: {"description": "Email verification and KYC approval required"},
        404: {"description": "Split rule or target destination not found"},
        409: {"description": "Draft rules cannot be resumed; use /activate instead"},
    },
)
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
