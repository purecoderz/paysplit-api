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
