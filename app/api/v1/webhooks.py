from fastapi import APIRouter, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.api.deps import DbSession, PaymentProviderDep
from app.schemas.salary_account import WebhookAckResponse
from app.services import webhook as webhook_service
from app.services.audit import get_client_ip

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


@router.post(
    "/payments/{provider}",
    response_model=WebhookAckResponse,
    status_code=status.HTTP_200_OK,
    summary="Receive signed payment and transfer webhooks",
    description="Verifies the raw-body HMAC signature (`x-paystack-signature`), deduplicates on `(provider, provider_event_id)` and `(provider, provider_reference)`, atomically posts double-entry ledger entries, triggers auto-splits on confirmed DVA pay-ins, and settles or reverses outbound transfers without ever regressing a finalized state.",
    response_description="Webhook acknowledged (`processed`, `duplicate`, or `ignored`)",
    responses={
        400: {"description": "Malformed webhook JSON or invalid payload fields"},
        401: {"description": "Missing or invalid HMAC webhook signature"},
        404: {"description": "Unsupported payment provider"},
        499: {"description": "Client disconnected before request body completed"},
    },
)
async def receive_payment_webhook(
    provider: str,
    request: Request,
    db: DbSession,
    payment_provider: PaymentProviderDep,
) -> WebhookAckResponse | Response:
    try:
        raw_body = await request.body()
    except ClientDisconnect:
        return Response(status_code=499)

    return await run_in_threadpool(
        webhook_service.process_payment_webhook,
        db,
        provider_name=provider,
        headers=request.headers,
        raw_body=raw_body,
        payment_provider=payment_provider,
        ip_address=get_client_ip(request),
    )
