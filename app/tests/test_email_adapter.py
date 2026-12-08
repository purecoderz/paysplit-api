import json

import httpx2
import pytest

from app.adapters.email_resend import ResendEmailProvider
from app.ports.email import EmailDeliveryError, EmailMessage
from app.tests.fakes import InMemoryEmailProvider


def test_resend_provider_sends_payload_and_idempotency_header() -> None:
    captured: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["json"] = json.loads(request.content.decode("utf-8"))
        return httpx2.Response(200, json={"id": "re_msg_001"})

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    provider = ResendEmailProvider(
        api_key="re_test_key",
        from_email="PaySplit <noreply@paysplit.test>",
        client=client,
    )

    msg_id = provider.send(
        EmailMessage(
            to="ada@example.com",
            subject="Verify your email",
            html="<p>Hello</p>",
            text="Hello",
            idempotency_key="verify-token-123",
        )
    )

    assert msg_id == "re_msg_001"
    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["headers"]["authorization"] == "Bearer re_test_key"
    assert captured["headers"]["idempotency-key"] == "verify-token-123"
    assert captured["json"] == {
        "from": "PaySplit <noreply@paysplit.test>",
        "to": ["ada@example.com"],
        "subject": "Verify your email",
        "html": "<p>Hello</p>",
        "text": "Hello",
    }


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_resend_provider_marks_429_and_5xx_retryable(status_code: int) -> None:
    client = httpx2.Client(
        transport=httpx2.MockTransport(lambda _req: httpx2.Response(status_code))
    )
    provider = ResendEmailProvider(api_key="re_test_key", client=client)

    with pytest.raises(EmailDeliveryError) as exc_info:
        provider.send(EmailMessage(to="ada@example.com", subject="Hi", html="<p>Hi</p>"))

    assert exc_info.value.retryable is True


def test_resend_provider_marks_4xx_non_retryable() -> None:
    client = httpx2.Client(
        transport=httpx2.MockTransport(
            lambda _req: httpx2.Response(422, json={"message": "Invalid recipient"})
        )
    )
    provider = ResendEmailProvider(api_key="re_test_key", client=client)

    with pytest.raises(EmailDeliveryError) as exc_info:
        provider.send(EmailMessage(to="bad", subject="Hi", html="<p>Hi</p>"))

    assert exc_info.value.retryable is False
    assert "Invalid recipient" in str(exc_info.value)


def test_resend_provider_marks_network_errors_retryable() -> None:
    def failing_handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out")

    client = httpx2.Client(transport=httpx2.MockTransport(failing_handler))
    provider = ResendEmailProvider(api_key="re_test_key", client=client)

    with pytest.raises(EmailDeliveryError) as exc_info:
        provider.send(EmailMessage(to="ada@example.com", subject="Hi", html="<p>Hi</p>"))

    assert exc_info.value.retryable is True


def test_resend_provider_rejects_missing_api_key() -> None:
    provider = ResendEmailProvider(api_key="")

    with pytest.raises(EmailDeliveryError) as exc_info:
        provider.send(EmailMessage(to="ada@example.com", subject="Hi", html="<p>Hi</p>"))

    assert exc_info.value.retryable is False


def test_in_memory_provider_deduplicates_by_idempotency_key() -> None:
    provider = InMemoryEmailProvider()
    msg = EmailMessage(
        to="ada@example.com",
        subject="Welcome",
        html="<p>Welcome</p>",
        idempotency_key="welcome-user-1",
    )

    first_id = provider.send(msg)
    second_id = provider.send(msg)

    assert first_id == second_id
    assert len(provider.sent) == 1
