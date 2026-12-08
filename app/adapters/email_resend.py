from typing import Any

import httpx2

from app.core.config import settings
from app.ports.email import EmailDeliveryError, EmailMessage

RESEND_EMAILS_URL = "https://api.resend.com/emails"


class ResendEmailProvider:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        from_email: str | None = None,
        timeout: float = 10.0,
        client: httpx2.Client | None = None,
    ) -> None:
        self._api_key = settings.RESEND_API_KEY if api_key is None else api_key
        self._from_email = settings.EMAIL_FROM if from_email is None else from_email
        self._timeout = timeout
        self._client = client

    def send(self, message: EmailMessage) -> str | None:
        if not self._api_key:
            raise EmailDeliveryError("RESEND_API_KEY is not configured", retryable=False)

        headers = {"Authorization": f"Bearer {self._api_key}"}
        if message.idempotency_key:
            if len(message.idempotency_key) > 256:
                raise ValueError("Idempotency-Key cannot exceed 256 characters")
            headers["Idempotency-Key"] = message.idempotency_key

        payload: dict[str, Any] = {
            "from": self._from_email,
            "to": [message.to],
            "subject": message.subject,
            "html": message.html,
        }
        if message.text is not None:
            payload["text"] = message.text

        try:
            if self._client is not None:
                response = self._client.post(
                    RESEND_EMAILS_URL, headers=headers, json=payload
                )
            else:
                with httpx2.Client(timeout=self._timeout) as client:
                    response = client.post(
                        RESEND_EMAILS_URL, headers=headers, json=payload
                    )
        except httpx2.HTTPError as exc:
            raise EmailDeliveryError(
                "Email provider network or timeout error", retryable=True
            ) from exc

        if 200 <= response.status_code < 300:
            try:
                body = response.json()
            except ValueError:
                return None
            return body.get("id") if isinstance(body, dict) else None

        if response.status_code == 429 or response.status_code >= 500:
            raise EmailDeliveryError(
                f"Email provider temporary error ({response.status_code})",
                retryable=True,
            )

        detail = response.text[:200]
        try:
            err_body = response.json()
            if isinstance(err_body, dict) and err_body.get("message"):
                detail = str(err_body["message"])
        except ValueError:
            pass
        raise EmailDeliveryError(
            f"Email rejected by provider ({response.status_code}): {detail}",
            retryable=False,
        )
