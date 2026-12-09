import os
from collections.abc import Generator

import dotenv
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

dotenv.load_dotenv()

import app.models  # noqa: F401, E402
from app.api.deps import (  # noqa: E402
    get_email_provider,
    get_kyc_provider_resolver,
    get_payment_provider,
)
from app.core import database  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import Base, get_db  # noqa: E402
from app.core.rate_limit import rate_limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.tests.fakes import (  # noqa: E402
    FakePaymentProvider,
    FakeVerificationProvider,
    InMemoryEmailProvider,
)

URL = os.getenv("DATABASE_URL_TEST")
if not URL:
    raise RuntimeError("DATABASE_URL_TEST is missing")
if URL == settings.DATABASE_URL:
    raise RuntimeError("DATABASE_URL_TEST must be different from DATABASE_URL")

engine = create_engine(URL, pool_pre_ping=True)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def override_get_db() -> Generator[Session, None, None]:
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def reset_db(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    rate_limiter.reset()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", TestingSessionLocal)
    yield
    rate_limiter.reset()
    engine.dispose()
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db(reset_db: None) -> Generator[Session, None, None]:
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def email_box() -> InMemoryEmailProvider:
    return InMemoryEmailProvider()


@pytest.fixture
def fake_kyc() -> FakeVerificationProvider:
    return FakeVerificationProvider()


@pytest.fixture
def fake_payments() -> FakePaymentProvider:
    return FakePaymentProvider()


@pytest.fixture
def client(
    reset_db: None,
    email_box: InMemoryEmailProvider,
    fake_kyc: FakeVerificationProvider,
    fake_payments: FakePaymentProvider,
) -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_email_provider] = lambda: email_box
    app.dependency_overrides[get_kyc_provider_resolver] = lambda: (
        lambda _country: fake_kyc
    )
    app.dependency_overrides[get_payment_provider] = lambda: fake_payments
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
