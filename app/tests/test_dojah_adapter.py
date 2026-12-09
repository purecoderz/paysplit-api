import json

import httpx2
import pytest

from app.adapters.kyc_dojah import (
    DojahVerificationProvider,
    normalize_liveness_score,
)
from app.adapters.router import UnsupportedKycRegionError, get_verification_provider
from app.models.kyc_verification import KycIdType, KycStageStatus
from app.ports.verification import VerificationProviderError


def test_normalize_liveness_score_clamps_and_rounds() -> None:
    assert normalize_liveness_score(98.6) == 99
    assert normalize_liveness_score(104.2) == 100
    assert normalize_liveness_score(-5.0) == 0
    assert normalize_liveness_score("87.4") == 87
    assert normalize_liveness_score(None) is None
    assert normalize_liveness_score(True) is None
    assert normalize_liveness_score(float("nan")) is None


def test_dojah_bvn_lookup_headers_and_normalization() -> None:
    captured: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        return httpx2.Response(
            200,
            json={
                "reference": "dj_ref_100",
                "entity": {"first_name": "JOHN", "last_name": "MUSA"},
            },
        )

    provider = DojahVerificationProvider(
        base_url="https://sandbox.dojah.io",
        app_id="app_test_123",
        secret_key="sk_test_raw_no_bearer",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )

    result = provider.verify_identity(
        id_type=KycIdType.BVN,
        id_number="22222222222",
        first_name="Ada",
        last_name="Lovelace",
    )

    assert result.status == KycStageStatus.APPROVED
    assert result.first_name == "JOHN"
    assert result.last_name == "MUSA"
    assert result.provider_reference == "dj_ref_100"
    assert captured["url"] == "https://sandbox.dojah.io/api/v1/kyc/bvn?bvn=22222222222"
    assert captured["headers"]["appid"] == "app_test_123"
    assert captured["headers"]["authorization"] == "sk_test_raw_no_bearer"


def test_dojah_identity_404_returns_rejected_and_424_is_retryable() -> None:
    not_found_provider = DojahVerificationProvider(
        app_id="app_1",
        secret_key="sk_1",
        client=httpx2.Client(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(404))
        ),
    )
    rejected = not_found_provider.verify_identity(
        id_type=KycIdType.NIN,
        id_number="00000000000",
        first_name="A",
        last_name="B",
    )
    assert rejected.status == KycStageStatus.REJECTED
    assert rejected.rejection_reason is not None

    upstream_down_provider = DojahVerificationProvider(
        app_id="app_1",
        secret_key="sk_1",
        client=httpx2.Client(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(424))
        ),
    )
    with pytest.raises(VerificationProviderError) as exc_info:
        upstream_down_provider.verify_identity(
            id_type=KycIdType.NIN,
            id_number="70123456789",
            first_name="A",
            last_name="B",
        )
    assert exc_info.value.retryable is True


def test_dojah_liveness_uses_provider_boolean_and_clamps_score_for_display() -> None:
    captured_body: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "entity": {
                    "liveness": {
                        "liveness_check": True,
                        "liveness_probability": 42.6,
                    }
                }
            },
        )

    provider = DojahVerificationProvider(
        app_id="app_1",
        secret_key="sk_1",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )

    result = provider.verify_liveness(
        selfie_base64="data:image/jpeg;base64,/9j/4AAQSkZJRg=="
    )
    assert captured_body == {"image": "/9j/4AAQSkZJRg=="}
    assert result.status == KycStageStatus.APPROVED
    assert result.liveness_score == 43


def test_region_router_selects_dojah_for_nigeria() -> None:
    provider = get_verification_provider("ng")
    assert isinstance(provider, DojahVerificationProvider)

    with pytest.raises(UnsupportedKycRegionError):
        get_verification_provider("US")


def _provider(handler) -> DojahVerificationProvider:
    return DojahVerificationProvider(
        app_id="app_1",
        secret_key="sk_1",
        client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


def _respond(status: int, body: object = None, *, content: bytes | None = None):
    def handler(_request: httpx2.Request) -> httpx2.Response:
        if content is not None:
            return httpx2.Response(status, content=content)
        return httpx2.Response(status, json=body)

    return handler


def _verify_nin(provider: DojahVerificationProvider):
    return provider.verify_identity(
        id_type=KycIdType.NIN, id_number="70123456789", first_name="A", last_name="B"
    )


def test_liveness_check_false_is_rejected_with_score() -> None:
    body = {
        "entity": {"liveness": {"liveness_check": False, "liveness_probability": 1.4}}
    }
    result = _provider(_respond(200, body)).verify_liveness(selfie_base64="abcdefgh")
    assert result.status == KycStageStatus.REJECTED
    assert result.liveness_score == 1
    assert result.rejection_reason is not None


@pytest.mark.parametrize("status", [400, 422])
def test_liveness_no_face_is_rejected(status: int) -> None:
    result = _provider(_respond(status, {})).verify_liveness(selfie_base64="abcdefgh")
    assert result.status == KycStageStatus.REJECTED


@pytest.mark.parametrize("body", [{}, {"entity": {}}, {"entity": {"liveness": None}}, []])
def test_liveness_malformed_body_is_rejected(body: object) -> None:
    result = _provider(_respond(200, body)).verify_liveness(selfie_base64="abcdefgh")
    assert result.status == KycStageStatus.REJECTED


@pytest.mark.parametrize("status", [429, 500, 503])
def test_liveness_provider_outage_is_retryable(status: int) -> None:
    with pytest.raises(VerificationProviderError) as exc_info:
        _provider(_respond(status, {})).verify_liveness(selfie_base64="abcdefgh")
    assert exc_info.value.retryable is True


def test_liveness_auth_failure_is_not_retryable() -> None:
    with pytest.raises(VerificationProviderError) as exc_info:
        _provider(_respond(401, {})).verify_liveness(selfie_base64="abcdefgh")
    assert exc_info.value.retryable is False


def test_liveness_invalid_json_is_retryable_error() -> None:
    with pytest.raises(VerificationProviderError) as exc_info:
        _provider(_respond(200, content=b"<html>oops</html>")).verify_liveness(
            selfie_base64="abcdefgh"
        )
    assert exc_info.value.retryable is True


def test_nin_success_hits_nin_endpoint_and_maps_names() -> None:
    captured: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        return httpx2.Response(
            200,
            json={
                "reference": 12345,
                "entity": {
                    "first_name": {"value": " ADA "},
                    "last_name": "LOVELACE",
                },
            },
        )

    result = _verify_nin(_provider(handler))
    assert captured["url"].endswith("/api/v1/kyc/nin?nin=70123456789")
    assert result.status == KycStageStatus.APPROVED
    assert result.first_name == "ADA"
    assert result.last_name == "LOVELACE"
    assert result.provider_reference == "12345"


@pytest.mark.parametrize("body", [{}, {"entity": {}}, {"entity": None}])
def test_identity_empty_entity_is_rejected(body: object) -> None:
    result = _verify_nin(_provider(_respond(200, body)))
    assert result.status == KycStageStatus.REJECTED


@pytest.mark.parametrize("status", [429, 500, 502])
def test_identity_outage_is_retryable(status: int) -> None:
    with pytest.raises(VerificationProviderError) as exc_info:
        _verify_nin(_provider(_respond(status, {})))
    assert exc_info.value.retryable is True


def test_identity_auth_failure_is_not_retryable() -> None:
    with pytest.raises(VerificationProviderError) as exc_info:
        _verify_nin(_provider(_respond(401, {})))
    assert exc_info.value.retryable is False


def test_identity_invalid_json_is_retryable_error() -> None:
    with pytest.raises(VerificationProviderError) as exc_info:
        _verify_nin(_provider(_respond(200, content=b"not json")))
    assert exc_info.value.retryable is True


def test_network_timeout_is_retryable_for_identity_and_liveness() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out", request=request)

    provider = _provider(handler)
    with pytest.raises(VerificationProviderError) as identity_exc:
        _verify_nin(provider)
    assert identity_exc.value.retryable is True
    with pytest.raises(VerificationProviderError) as liveness_exc:
        provider.verify_liveness(selfie_base64="abcdefgh")
    assert liveness_exc.value.retryable is True


def test_missing_credentials_is_not_retryable() -> None:
    provider = DojahVerificationProvider(app_id="", secret_key="")
    with pytest.raises(VerificationProviderError) as exc_info:
        _verify_nin(provider)
    assert exc_info.value.retryable is False
