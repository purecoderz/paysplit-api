import uuid

from app.ports.email import EmailMessage


class InMemoryEmailProvider:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self._seen_keys: dict[str, str] = {}

    def send(self, message: EmailMessage) -> str:
        if message.idempotency_key and message.idempotency_key in self._seen_keys:
            return self._seen_keys[message.idempotency_key]

        msg_id = f"mem_{uuid.uuid4().hex[:12]}"
        self.sent.append(message)
        if message.idempotency_key:
            self._seen_keys[message.idempotency_key] = msg_id
        return msg_id
