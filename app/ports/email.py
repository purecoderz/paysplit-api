from dataclasses import dataclass
from typing import Protocol


class EmailDeliveryError(Exception):
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class EmailMessage:
    to: str
    subject: str
    html: str
    text: str | None = None
    idempotency_key: str | None = None


class EmailProvider(Protocol):
    def send(self, message: EmailMessage) -> str | None: ...

